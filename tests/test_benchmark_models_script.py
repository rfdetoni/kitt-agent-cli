"""Exercise orchestration without model weights, GPU or real tool calls."""
import hashlib
import json
import subprocess
from pathlib import Path
import sys


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "benchmark-models.sh"


def test_download_and_benchmark_mock(tmp_path):
    import os
    if sys.platform != "linux":
        import pytest
        pytest.skip("Linux-only benchmark orchestration")

    data = b"GGUF-test-fixture"
    sha = hashlib.sha256(data).hexdigest()
    script = tmp_path / "benchmark.sh"
    content = SCRIPT.read_text()
    # Change only the test copy's catalog entry. Production hashes stay pinned.
    old = '396705472, "ac2d97712095a558e31573f62f466a3f9d93990898b0ec79d7c974c1780d524a"'
    assert old in content
    script.write_text(content.replace(old, f'{len(data)}, "{sha}"'))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    def write_exe(name, code):
        path = bin_dir / name
        path.write_text(f"#!{sys.executable}\n" + code)
        path.chmod(0o700)
        return path

    write_exe("curl", f"""
import pathlib, sys
assert 'https://huggingface.co/unsloth/' in sys.argv[-1]
assert '--continue-at' in sys.argv
pathlib.Path(sys.argv[sys.argv.index('--output')+1]).write_bytes({data!r})
""")
    fake_inference = write_exe("kitt-inference", """
import http.server, json, os, pathlib, sys
args = sys.argv
alias = args[args.index('--alias')+1]
host, port = args[args.index('--addr')+1].split(':')
assert host == '127.0.0.1'
assert '--gpu' in args and args[args.index('--backend')+1] == 'cuda'
cache = pathlib.Path(os.environ['KITT_INFERENCE_CUBIN_CACHE_DIR'])
assert cache.name == 'inference-cubins' and cache.is_dir()
assert not cache.is_relative_to(pathlib.Path(os.environ['HOME']))
(cache/'kernel.cubin').write_bytes(b'kernel')
polls = 0
class Server(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        global polls
        if self.path == '/v1/status':
            polls += 1
            response = {'state':'loading' if polls == 1 else 'ready'}
        elif self.path == '/v1/models':
            response = {'data':[{'id':alias, 'loaded':polls >= 3}]}
        elif self.path == '/props':
            assert polls >= 3
            response = {'provider':'kitt-inference', 'loaded_model':alias,
                'backend':'cuda', 'device':'Mock RTX', 'context_window':8192,
                'build_info':'kitt-inference mock', 'cpu_avx2':True,
                'capabilities':['full_chat','grammar','json_schema']}
        else:
            raise AssertionError(self.path)
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(response).encode())
    def do_POST(self):
        assert polls >= 3
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        assert body['model'] == alias and body['stream']
        self.send_response(200)
        self.send_header('Content-Type','text/event-stream')
        self.end_headers()
        for obj in [
            {'choices':[{'delta':{'content':'print(1)'}, 'finish_reason':None}]},
            {'choices':[{'delta':{}, 'finish_reason':'stop'}]},
            {'choices':[], 'usage':{'completion_tokens':8,'prompt_tokens':20},
             'timings':{'predicted_per_second':42}},
        ]:
            self.wfile.write(('data: '+json.dumps(obj)+'\\n\\n').encode())
        self.wfile.write(b'data: [DONE]\\n\\n')
http.server.HTTPServer((host,int(port)),Server).serve_forever()
""")
    source = tmp_path / "agent"
    (source/"benchmarks").mkdir(parents=True)
    (source/"benchmarks/small_model_e2e.py").write_text("""
import json, os, pathlib, sys
assert 'KITT_INFERENCE_CUBIN_CACHE_DIR' not in os.environ
assert '--live' in sys.argv and 'edit' in sys.argv
assert sys.argv[sys.argv.index('--base-url')+1].startswith('http://127.0.0.1:')
pathlib.Path(sys.argv[sys.argv.index('--output')+1]).write_text(json.dumps({
 'passed': True, 'completion_rate': 1.0, 'wire_model_calls': 2,
 'scenarios':[{'validation_strong_network_isolated':True,'complete_measured_usage':True,
  'measured_prompt_tokens':20,'measured_completion_tokens':10,'duration_ms':1000}]
}))
""")
    subprocess.run(["git","init",str(source)],check=True,capture_output=True)
    subprocess.run(["git","-C",str(source),"-c","user.name=Fixture","-c","user.email=fixture@example.invalid",
                    "commit","--allow-empty","-m","fixture"],check=True,capture_output=True)
    output = tmp_path / "data"
    args = ["bash",str(script),"--quick","--data-dir",str(output),"--agent-source",str(source),
            "--agent-python",sys.executable,"--inference",str(fake_inference),"--startup-timeout","10",
            "--backend","cuda"]
    env = {**os.environ,"PATH":f"{bin_dir}:{os.environ['PATH']}"}
    result = subprocess.run(args,env=env,capture_output=True,text=True,timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    run = next(output.glob("run-*"))
    report = json.loads((run/"report.json").read_text())
    row = report["results"][0]
    assert row["status"] == "passed" and not report["errors"]
    assert row["startup_s"] >= 0.5
    assert row["backend_actual"] == "cuda" and row["device_actual"] == "Mock RTX"
    assert row["inference_version"] == "kitt-inference mock" and row["cpu_avx2"] is True
    assert row["kernel_cache"] == {"policy":"private_persistent_cubins","entries_before":0,"entries_ready":1}
    assert row["cold"]["native_timings"]["predicted_per_second"] == 42
    assert row["warm"]["usage"]["completion_tokens"] == 8
    assert "passed" in (run/"report.csv").read_text()
    assert (output/"models/Qwen3-0.6B-Q4_K_M.gguf").read_bytes() == data
    # A fresh process retains only the private CUDA cache, not its HOME.
    again = subprocess.run(args,env=env,capture_output=True,text=True,timeout=15)
    assert again.returncode == 0 and "Validado:" in again.stdout
    run2 = next(p for p in output.glob("run-*") if p != run)
    row2 = json.loads((run2/"report.json").read_text())["results"][0]
    assert row2["kernel_cache"]["entries_before"] == 1
    assert (run2/"0.6B/home") != (run/"0.6B/home")
    # A fallback must fail before either timed generation.
    fake_inference.write_text(fake_inference.read_text().replace("'backend':'cuda'", "'backend':'vulkan'"))
    mismatch = subprocess.run(args,env=env,capture_output=True,text=True,timeout=15)
    assert mismatch.returncode != 0
    run3 = next(p for p in output.glob("run-*") if p not in (run, run2))
    mismatch_report = json.loads((run3/"report.json").read_text())
    assert mismatch_report["results"][0]["backend_actual"] == "vulkan"
    assert "cold" not in mismatch_report["results"][0]
    assert "Nenhum fallback" in mismatch_report["errors"][0]["error"]
    (output/"models/Qwen3-0.6B-Q4_K_M.gguf").write_bytes(b"bad")
    corrupt = subprocess.run(args+["--download-only"],env=env,capture_output=True,text=True,timeout=10)
    assert corrupt.returncode != 0

    # Missing or malformed readiness metadata cannot wait through the full deadline.
    existing_runs = set(output.glob("run-*"))
    fake_inference.write_text(fake_inference.read_text().replace("'state':'loading' if polls == 1 else 'ready'", "'unknown_state':True"))
    (output/"models/Qwen3-0.6B-Q4_K_M.gguf").write_bytes(data)
    bad_metadata = subprocess.run(args,env=env,capture_output=True,text=True,timeout=10)
    assert bad_metadata.returncode != 0
    invalid_run = (set(output.glob("run-*")) - existing_runs).pop()
    invalid_report = json.loads((invalid_run/"report.json").read_text())
    assert "Estado ausente ou inválido" in invalid_report["errors"][0]["error"]
    assert "cold" not in invalid_report["results"][0]

    # Unsafe cache symlink must never be followed.
    cubins = output/"inference-cubins"
    moved = output/"moved-cache"
    cubins.rename(moved)
    cubins.symlink_to(moved, target_is_directory=True)
    (output/"models/Qwen3-0.6B-Q4_K_M.gguf").write_bytes(data)
    existing_runs = set(output.glob("run-*"))
    blocked = subprocess.run(args,env=env,capture_output=True,text=True,timeout=15)
    assert blocked.returncode != 0
    run5 = (set(output.glob("run-*")) - existing_runs).pop()
    assert "sem symlink" in json.loads((run5/"report.json").read_text())["errors"][0]["error"]
