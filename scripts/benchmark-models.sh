#!/usr/bin/env bash
# Executar: bash scripts/benchmark-models.sh --quick
# Requer Python 3, curl, Git, kitt-inference e o ambiente do Agent (Python 3.14+).
set -euo pipefail
exec python3 - "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)" "$@" <<'PY'
import argparse
import csv
import hashlib
import http.client
import json
import os
import platform
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

# Revisions and LFS SHA-256 from HF API (?blobs=true), verified 2026-12-23.
CATALOG = {
    "0.6B": ("unsloth/Qwen3-0.6B-GGUF", "50968a4468ef4233ed78cd7c3de230dd1d61a56b", "Qwen3-0.6B-Q4_K_M.gguf", 396705472, "ac2d97712095a558e31573f62f466a3f9d93990898b0ec79d7c974c1780d524a"),
    "1.7B": ("unsloth/Qwen3-1.7B-GGUF", "d7f544eead698dbd1f15126ef60b45a1e1933222", "Qwen3-1.7B-Q4_K_M.gguf", 1107409472, "b139949c5bd74937ad8ed8c8cf3d9ffb1e99c866c823204dc42c0d91fa181897"),
    "4B": ("Qwen/Qwen3-4B-GGUF", "bc640142c66e1fdd12af0bd68f40445458f3869b", "Qwen3-4B-Q4_K_M.gguf", 2497280256, "7485fe6f11af29433bc51cab58009521f205840f5b4ae3a32fa7f92e8534fdf5"),
    "8B": ("Qwen/Qwen3-8B-GGUF", "7c41481f57cb95916b40956ab2f0b139b296d974", "Qwen3-8B-Q4_K_M.gguf", 5027783488, "d98cdcbd03e17ce47681435b5150e34c1417f50b5c0019dd560e4882c5745785"),
}
script_dir = Path(sys.argv[1])
p = argparse.ArgumentParser(description="Baixe GGUFs Qwen3 Q4_K_M e meça Inference + tarefas reais do Agent, apenas em loopback.")
p.add_argument("--data-dir", type=Path, default=Path.cwd() / "kitt-bench-data")
p.add_argument("--model", choices=CATALOG, action="append", help="Repetível; padrão: todos")
p.add_argument("--quick", action="store_true", help="Somente 0.6B e tarefa edit, salvo --model")
p.add_argument("--download-only", action="store_true")
p.add_argument("--backend", choices=("cpu", "cuda", "vulkan", "hip"), default="cpu")
p.add_argument("--inference", default="kitt-inference", help="Binário local compilado/instalado")
p.add_argument("--agent-provider", choices=("kitt-inference", "openai-compatible"), default="kitt-inference")
p.add_argument("--agent-source", type=Path, help="Checkout do Agent CLI (padrão: repositório do script)")
p.add_argument("--agent-python", help="Interpretador 3.14+ com dependências do Agent instaladas")
p.add_argument("--ctx", type=int, choices=(4096,8192,16384,32768), default=8192)
p.add_argument("--repeats", type=int, choices=range(1, 21), default=1, metavar="1..20")
p.add_argument("--startup-timeout", type=int, default=600)
p.add_argument("--request-timeout", type=int, default=300)
p.add_argument("--list-models", action="store_true")
a = p.parse_args(sys.argv[2:])
if a.list_models:
    for name, (repo, rev, file, size, sha) in CATALOG.items():
        print(f"{name}: {size/2**30:.2f} GiB | {repo}/resolve/{rev}/{file} | sha256={sha}")
    sys.exit(0)
if min(a.startup_timeout, a.request_timeout) <= 0:
    p.error("Timeouts devem ser positivos.")
models = list(dict.fromkeys(a.model or (["0.6B"] if a.quick else CATALOG)))
root = a.data_dir.resolve()
os.umask(0o077)
root.mkdir(parents=True, exist_ok=True)
# Each run owns a new private directory; immutable downloads have a separate lock.
import tempfile
import fcntl
run = Path(tempfile.mkdtemp(prefix="run-", dir=root))
cache = root / "models"
if cache.is_symlink():
    sys.exit("Diretório models não pode ser symlink.")
cache.mkdir(exist_ok=True)
print(f"Relatório: {run}", flush=True)

def sha256(path):
    with path.open("rb") as f:
        h = hashlib.sha256()
        for block in iter(lambda: f.read(4*1024*1024), b""):
            h.update(block)
        return h.hexdigest()

def download(name):
    repo, rev, file, size, sha = CATALOG[name]
    dest = cache / file
    part = cache / (file + ".part")
    if dest.is_symlink() or part.is_symlink():
        raise RuntimeError("Arquivo de modelo não pode ser symlink")
    if dest.exists():
        if dest.stat().st_size != size or sha256(dest) != sha:
            raise RuntimeError(f"Modelo inválido: {dest}. Mova-o manualmente e tente novamente.")
        print(f"Validado: {file}", flush=True)
        return dest
    existing = part.stat().st_size if part.exists() else 0
    if existing > size:
        raise RuntimeError(f"Download parcial inválido: {part}")
    if shutil.disk_usage(cache).free < size-existing + 128*1024*1024:
        raise RuntimeError(f"Espaço em disco insuficiente para {file}")
    if existing != size:
        subprocess.run(["curl", "--disable", "--fail", "--location", "--proto", "=https",
                        "--proto-redir", "=https", "--retry", "3", "--connect-timeout", "30",
                        "--continue-at", "-", "--output", str(part),
                        f"https://huggingface.co/{repo}/resolve/{rev}/{file}"], check=True)
    if part.stat().st_size != size or sha256(part) != sha:
        raise RuntimeError(f"SHA-256 inválido: {part}. Mova-o manualmente e tente novamente.")
    part.rename(dest)
    return dest

class EndpointHTTPError(RuntimeError):
    def __init__(self, status, path):
        self.status = status
        super().__init__(f"HTTP {status} em {path}")

def endpoint(port, path, payload=None, timeout=5):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET" if payload is None else "POST", path,
                     None if payload is None else json.dumps(payload), {"Content-Type": "application/json"})
        res = conn.getresponse()
        if res.status != 200:
            raise EndpointHTTPError(res.status, path)
        body = res.read(1024 * 1024 + 1)
        if len(body) > 1024 * 1024:
            raise RuntimeError(f"Resposta de metadados excede 1 MiB em {path}")
        try:
            data = json.loads(body)
        except ValueError as exc:
            raise RuntimeError(f"Metadados JSON inválidos em {path}; requer Inference >= 0.2.4") from exc
        if not isinstance(data, dict):
            raise RuntimeError(f"Metadados inválidos em {path}; requer Inference >= 0.2.4")
        return data
    finally:
        conn.close()

def ready_metadata(proc, port, alias, started):
    # Discovery includes the loading alias. Require explicit readiness before
    # timing the first generation; a slow kernel compile belongs to startup.
    deadline = started + a.startup_timeout
    last_state = "sem resposta"
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"Inference terminou: {proc.returncode}; consulte inference.log")
        try:
            timeout = max(0.001, min(5, deadline - time.monotonic()))
            status = endpoint(port, "/v1/status", timeout=timeout)
            last_state = status.get("state")
            if last_state not in ("ready", "loading", "busy", "idle_unloaded", "unavailable"):
                raise RuntimeError("Estado ausente ou inválido em /v1/status; requer Inference >= 0.2.4")
            if last_state == "ready":
                timeout = max(0.001, min(5, deadline - time.monotonic()))
                listing = endpoint(port, "/v1/models", timeout=timeout)
                entries = listing.get("data")
                if not isinstance(entries, list) or not all(isinstance(m, dict) for m in entries):
                    raise RuntimeError("Listagem de modelos inválida; requer Inference >= 0.2.4")
                model = next((m for m in entries if m.get("id") == alias), None)
                if model is not None and type(model.get("loaded")) is not bool:
                    raise RuntimeError("Modelo sem indicador loaded; requer Inference >= 0.2.4")
                if model is not None and model["loaded"]:
                    timeout = max(0.001, min(5, deadline - time.monotonic()))
                    props = endpoint(port, "/props", timeout=timeout)
                    if props.get("provider") != "kitt-inference" or props.get("loaded_model") != alias:
                        raise RuntimeError("Metadados não correspondem ao modelo local carregado")
                    if (status.get("boot_id") and props.get("boot_id")
                            and status["boot_id"] != props["boot_id"]):
                        raise RuntimeError("Servidor mudou durante o startup")
                    if (model.get("model_fingerprint") and props.get("model_fingerprint")
                            and model["model_fingerprint"] != props["model_fingerprint"]):
                        raise RuntimeError("Identidade do modelo mudou durante o startup")
                    if proc.poll() is None and time.monotonic() < deadline:
                        return props
        except EndpointHTTPError as exc:
            if exc.status in (401, 403, 404, 405):
                raise RuntimeError(f"{exc}; verifique Inference >= 0.2.4 e consulte inference.log") from exc
            last_state = str(exc)
        except (OSError, http.client.HTTPException):
            pass
        time.sleep(max(0, min(0.25, deadline - time.monotonic())))
    raise RuntimeError(f"Modelo indisponível no prazo ({last_state}); consulte inference.log")

def validate_inference(props):
    backend = props.get("backend")
    if backend != a.backend:
        raise RuntimeError(f"Backend solicitado {a.backend!r}, efetivo {backend!r}; "
                           "atualize para Inference >= 0.2.4 se a informação estiver ausente. Nenhum fallback.")
    if props.get("context_window") != a.ctx:
        raise RuntimeError(f"Contexto solicitado {a.ctx}, efetivo {props.get('context_window')!r}")
    if a.agent_provider == "kitt-inference":
        caps = props.get("capabilities")
        required = {"full_chat", "grammar", "json_schema"}
        if not isinstance(caps, list) or not required <= {c for c in caps if isinstance(c, str)}:
            raise RuntimeError(f"Inference nativo sem capacidades {sorted(required)}; "
                               "atualize o Inference ou escolha explicitamente --agent-provider openai-compatible.")

def private_cubin_cache():
    # Only this benchmark cache is reused. Never point it at the user's
    # personal cache (calibration/profiles), HOME or XDG config/data/cache.
    parent = root.stat()
    if parent.st_uid != os.getuid() or parent.st_mode & 0o022:
        raise RuntimeError("Diretório de benchmark deve pertencer ao usuário e não permitir escrita de terceiros")
    directory = root / "inference-cubins"
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError("Cache de cubins deve ser diretório privado do usuário, sem symlink")
    for entry in directory.iterdir():
        info = entry.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            raise RuntimeError("Entrada não privada ou link no cache de cubins")
    return directory

def stream(port, model):
    # First generation after explicit readiness; the second repeats the same
    # prompt. Neither implies cold OS page or compiled kernel caches.
    req = {"model": model, "messages": [{"role":"user", "content":"Write Python code for a stable merge sort, with brief comments. Code only."}],
           "temperature": 0, "max_tokens": 128, "stream": True,
           "stream_options": {"include_usage": True}, "chat_template_kwargs": {"enable_thinking": False}}
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=a.request_timeout)
    start = time.monotonic()
    first = first_text = None
    usage = timings = None
    done = finished = False
    try:
        conn.request("POST", "/v1/chat/completions", json.dumps(req), {"Content-Type":"application/json"})
        res = conn.getresponse()
        if res.status != 200:
            raise RuntimeError(f"Benchmark HTTP {res.status}: {res.read(512)!r}")
        for line in res:
            now = time.monotonic()
            if now - start > a.request_timeout:
                raise TimeoutError("Deadline de streaming excedido")
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                done = True
                break
            chunk = json.loads(data)
            usage = chunk.get("usage") or usage
            timings = chunk.get("timings") or timings
            for choice in chunk.get("choices", []):
                d = choice.get("delta", {})
                if d.get("content") or d.get("reasoning_content") or d.get("tool_calls"):
                    first = now if first is None else first
                if d.get("content") and first_text is None:
                    first_text = now
                finished |= bool(choice.get("finish_reason"))
        if not (done and finished and first is not None):
            raise RuntimeError("Stream incompleto ou sem geração")
        duration = time.monotonic()-start
        return {"ttft_s": first-start, "first_text_s": None if first_text is None else first_text-start,
                "wall_s": duration, "usage": usage, "native_timings": timings,
                "overall_output_tps": usage["completion_tokens"]/duration if usage and isinstance(usage.get("completion_tokens"), int) else None}
    finally:
        conn.close()

def local_env(home):
    home.mkdir(mode=0o700)
    # Do not import personal state, credentials, proxies or configured failover.
    keys = ("PATH","LANG","LC_ALL","TZ","LD_LIBRARY_PATH","CUDA_VISIBLE_DEVICES","HIP_VISIBLE_DEVICES","ROCR_VISIBLE_DEVICES","VK_DRIVER_FILES","VK_ICD_FILENAMES")
    return {**{k:os.environ[k] for k in keys if k in os.environ},
            "HOME": str(home), "XDG_DATA_HOME": str(home / "data"), "XDG_CONFIG_HOME":str(home/"config"),
            "XDG_CACHE_HOME":str(home/"cache"), "KITT_HOME":str(home/"kitt"),
            "KITT_DAEMON":"0", "KITT_SCHEDULER":"0", "KITT_MEMORY_AUTOSTART":"0", "KITT_PROVIDER_FAILOVER":"0",
            "NO_PROXY":"127.0.0.1,localhost"}

def stop(proc):
    # Kill only the process group we created, even if leader has exited.
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()

def launch(argv, env, log_path, timeout=None):
    with log_path.open("wb") as log:
        proc = subprocess.Popen(argv, env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
        if timeout is None:
            return proc
        try:
            return proc.wait(timeout=timeout)
        finally:
            stop(proc)

def agent_setup():
    source = (a.agent_source or script_dir.parent).resolve()
    if not (source / "benchmarks/small_model_e2e.py").is_file():
        if a.agent_source:
            raise RuntimeError("Checkout do Agent inválido: falta benchmarks/small_model_e2e.py")
        source = run / "agent-source"
        subprocess.run(["git","clone","--depth","1","https://github.com/rfdetoni/kitt-agent-cli.git",str(source)],check=True)
    if a.agent_python:
        py = shutil.which(a.agent_python)
    elif (source / ".venv/bin/python").is_file():
        py = str(source / ".venv/bin/python")
    else:
        if not shutil.which("uv"):
            raise RuntimeError("Instale uv ou indique --agent-python com ambiente Python 3.14+ do Agent.")
        env = os.environ.copy()
        env["UV_PROJECT_ENVIRONMENT"] = str(run / "agent-venv")
        env["UV_CACHE_DIR"] = str(root / "uv-cache")
        env["UV_PYTHON_INSTALL_DIR"] = str(root / "uv-python")
        subprocess.run(["uv","sync","--locked","--project",str(source),"--python","3.14"],env=env,check=True)
        py = str(run / "agent-venv/bin/python")
    if not py:
        raise RuntimeError("Interpretador --agent-python não encontrado")
    rev = subprocess.check_output(["git","-C",str(source),"rev-parse","HEAD"],text=True).strip()
    dirty = bool(subprocess.check_output(["git","-C",str(source),"status","--porcelain"],text=True))
    return source, py, rev, dirty

# SIGTERM must also unwind the current benchmark and owned child process.
def interrupted(signum, frame):
    raise KeyboardInterrupt

signal.signal(signal.SIGTERM, interrupted)
results = []
errors = []
def finish():
    (run/"report.json").write_text(json.dumps({"backend_requested":a.backend,"context_window":a.ctx,
        "host":{"platform":platform.system(),"machine":platform.machine(),"cpu_count":os.cpu_count()},
        "results":results,"errors":errors},indent=2)+"\n")
    cols = ["model","status","startup_s","backend_actual","inference_version","cold_ttft_s","warm_ttft_s","cold_native_tps","warm_native_tps","agent_completion_rate",
            "agent_calls","agent_input_tokens","agent_output_tokens","agent_duration_s"]
    with (run/"report.csv").open("w",newline="") as f:
        writer = csv.DictWriter(f,fieldnames=cols)
        writer.writeheader()
        for row in results:
            cold, warm = row.get("cold",{}), row.get("warm",{})
            agent = row.get("agent",{})
            scenarios = agent.get("scenarios",[])
            complete = bool(scenarios) and all(s.get("complete_measured_usage") is True for s in scenarios)
            writer.writerow({"model":row["model"],"status":row["status"],"startup_s":row.get("startup_s"),
                "backend_actual":row.get("backend_actual"),"inference_version":row.get("inference_version"),"cold_ttft_s":cold.get("ttft_s"),
                "warm_ttft_s":warm.get("ttft_s"),"cold_native_tps":(cold.get("native_timings") or {}).get("predicted_per_second"),
                "warm_native_tps":(warm.get("native_timings") or {}).get("predicted_per_second"),
                "agent_completion_rate":agent.get("completion_rate"),"agent_calls":agent.get("wire_model_calls"),
                "agent_input_tokens":sum(x["measured_prompt_tokens"] for x in scenarios) if complete else None,
                "agent_output_tokens":sum(x["measured_completion_tokens"] for x in scenarios) if complete else None,
                "agent_duration_s":sum(x["duration_ms"] for x in scenarios)/1000 if scenarios else None})
    print(f"Resultado: {run/'report.csv'} e report.json",flush=True)

try:
    lock = cache / ".download.lock"
    if lock.is_symlink():
        raise RuntimeError("Lock de download não pode ser symlink")
    paths = {}
    with lock.open("a") as fd:
        fcntl.flock(fd,fcntl.LOCK_EX)
        for name in models:
            try:
                paths[name] = download(name)
            except (RuntimeError, OSError, subprocess.SubprocessError) as e:
                errors.append({"model":name,"phase":"download","error":str(e)})
    if a.download_only:
        results.extend({"model":name,"status":"downloaded","sha256":CATALOG[name][-1]} for name in paths)
    else:
        binary = shutil.which(a.inference)
        if not binary:
            raise RuntimeError("kitt-inference não encontrado; use --inference /caminho/binário")
        source, py, rev, dirty = agent_setup()
        fingerprint = sha256(Path(binary).resolve())
        cubins = private_cubin_cache() if a.backend == "cuda" else None
        for name, model_path in paths.items():
            row = {"model":name,"sha256":CATALOG[name][-1],"revision":CATALOG[name][1],"agent_commit":rev,"agent_dirty":dirty,"inference_binary_sha256":fingerprint,"status":"error"}
            results.append(row)
            proc = None
            sub = run / name
            sub.mkdir()
            env = local_env(sub/"home")
            inference_env = env.copy()
            if cubins is not None:
                inference_env["KITT_INFERENCE_CUBIN_CACHE_DIR"] = str(cubins)
                row["kernel_cache"] = {"policy":"private_persistent_cubins",
                                       "entries_before":sum(1 for _ in cubins.glob("*.cubin"))}
            # Reserve a likely free port, then require the owned server to remain
            # alive and advertise the exact run-unique alias before any request.
            with socket.socket() as sock:
                sock.bind(("127.0.0.1",0))
                port = sock.getsockname()[1]
            alias = f"kitt-bench-{run.name}-{name}"
            argv = [binary,"serve","--model",str(model_path),"--alias",alias,"--ctx",str(a.ctx),"--think","false","--addr",f"127.0.0.1:{port}"]
            argv += ["--fast-cpu"] if a.backend == "cpu" else ["--gpu","--backend",a.backend]
            try:
                started = time.monotonic()
                proc = launch(argv,inference_env,sub/"inference.log")
                props = ready_metadata(proc,port,alias,started)
                row["startup_s"] = time.monotonic()-started
                row["inference_version"] = props.get("build_info")
                row["inference_build_revision"] = props.get("build_revision")
                row["cpu_avx2"] = props.get("cpu_avx2")
                row["backend_actual"] = props.get("backend")
                row["device_actual"] = props.get("device")
                row["context_window_actual"] = props.get("context_window")
                row["capabilities"] = props.get("capabilities")
                row["model_fingerprint"] = props.get("model_fingerprint")
                validate_inference(props)
                if cubins is not None:
                    row["kernel_cache"]["entries_ready"] = sum(1 for _ in cubins.glob("*.cubin"))
                row["cold"] = stream(port,alias)
                row["warm"] = stream(port,alias)
                report = sub/"agent.json"
                cmd = [py,str(source/"benchmarks/small_model_e2e.py"),"--live","--provider",a.agent_provider,"--model",alias,
                       "--base-url",f"http://127.0.0.1:{port}/v1","--context-window",str(a.ctx),
                       "--repeats",str(a.repeats),"--model-sha256",row["sha256"],"--cache-condition","uncontrolled",
                       "--output",str(report)]
                cmd += ["--only","edit"] if a.quick else ["--extended"]
                count = 1 if a.quick else 5
                rc = launch(cmd,env,sub/"agent.log",timeout=count*a.repeats*660+60)
                if report.exists():
                    row["agent"] = json.loads(report.read_text())
                if rc not in (0,1) or not row.get("agent"):
                    detail = row.get("agent", {}).get("error")
                    raise RuntimeError(f"Agent indisponível: exit {rc}; consulte agent.log"
                                       + (f": {detail}" if isinstance(detail, str) else ""))
                if rc == 0 and row["agent"].get("passed") and all(s.get("validation_strong_network_isolated") for s in row["agent"]["scenarios"]):
                    row["status"] = "passed"
                else:
                    row["status"] = "failed"
                    errors.append({"model":name,"phase":"agent","error":"Tarefa(s) falharam ou isolamento não comprovado"})
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as e:
                errors.append({"model":name,"phase":"benchmark","error":str(e)})
            finally:
                if proc is not None:
                    stop(proc)
                finish()
except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as e:
    errors.append({"phase":"setup","error":str(e)})
except KeyboardInterrupt:
    errors.append({"phase":"run","error":"Interrompido pelo operador"})
finally:
    finish()
sys.exit(1 if errors else 0)
PY
