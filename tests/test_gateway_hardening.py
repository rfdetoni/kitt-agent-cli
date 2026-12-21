from types import SimpleNamespace
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch
import pytest
from kitt.adapters.providers.privacy import profile_processing_is_local
from kitt.domain.local_model import is_local_profile
from kitt.adapters.providers.http_security import TransportCancellation, TransportCancelled, cancellation_scope, secure_urlopen
from kitt.application.context_envelope import ContextEnvelopeBuilder
from kitt_protocol import ContextKind, ContextTrust, ContextStability
from kitt.memory.shared_client import KittMemoryClient, KittMemoryUnavailable
from kitt.tools.registry import ToolRegistry
from kitt.core.execution_budget import ExecutionBudgetLedger, ExecutionBudgetExceeded
from kitt_protocol import ExecutionBudget


@pytest.mark.parametrize('scheme', ['HTTP', 'HTTPS'])
def test_cancellable_connection_preserves_response_timeout_before_headers(scheme):
    import http.client
    from kitt.adapters.providers import http_security

    parent = getattr(http.client, scheme + 'Connection')
    connection_type = getattr(http_security, '_Cancellable' + scheme + 'Connection')
    connection = connection_type('127.0.0.1', timeout=30)
    sock = Mock()
    def connect(instance):
        assert instance.timeout == 10
        instance.sock = sock
    token = TransportCancellation()
    with patch.object(parent, 'connect', connect), cancellation_scope(token):
        connection.connect()
        sock.settimeout.assert_called_once_with(30)
        assert connection.timeout == 30
        with patch.object(http_security._CANCELLABLE_OPENER, 'open', return_value=Mock(headers={}, fp=None)) as opener:
            secure_urlopen('http://127.0.0.1', timeout=30).close()
            assert opener.call_args.kwargs['timeout'] == 30
    token.cancel()
    sock.shutdown.assert_called_once()


def test_gateway_bind_address_never_implies_local_processing():
    assert not profile_processing_is_local(SimpleNamespace(backend='kitt-proxy', base_url='http://127.0.0.1:3000'))
    assert not profile_processing_is_local(SimpleNamespace(backend='ollama', base_url='https://remote.example'))
    assert profile_processing_is_local(SimpleNamespace(backend='ollama', base_url='http://127.0.0.1:11434'))
    assert not profile_processing_is_local(SimpleNamespace(backend='lmstudio', base_url=''))
    assert not profile_processing_is_local(SimpleNamespace(backend='ollama', protocol='openai-chat-completions', base_url=''))


@pytest.mark.parametrize('url', [
    'http://localhost:80@remote.example',
    'http://127.0.0.1:80@remote.example',
    'http://[::1]:80@remote.example',
])
def test_local_model_budget_does_not_trust_url_userinfo(url):
    profile = SimpleNamespace(backend='ollama', base_url=url)
    assert not is_local_profile(profile)
    assert not profile_processing_is_local(profile)


def test_user_surface_action_uses_canonical_validation_without_wrapper_approval(tmp_path):
    from kitt.security.context import ExecutionSecurityContext
    from kitt.surfaces.service import SurfaceService
    registry = ToolRegistry(root_dir=str(tmp_path))
    service = SurfaceService()
    registry.surface_service = service
    service.publish({'id': 'ui', 'catalog_id': 'kitt.core.v1', 'root': 'button',
                     'components': [{'id': 'button', 'component': 'Button',
                                     'props': {'label': 'Apply', 'action': 'apply'}, 'children': []}]})
    security = ExecutionSecurityContext.create_user_context(
        workspace_id=registry.workspace_id, conversation_id='session', turn_id='click', capabilities=())
    args = {'operation': 'surface.action', 'arguments': {
        'surface_id': 'ui', 'component_id': 'button', 'action': 'apply'}}
    try:
        result = registry.execute_tool('kitt_runtime', args, 'click', 'session',
                                       registry.workspace_id, ['kitt_runtime'], origin='USER', security_context=security)
        assert result.success, result.error
        assert not result.requires_approval
        args['arguments']['action'] = 'unregistered'
        assert not registry.execute_tool('kitt_runtime', args, 'click', 'session',
                                         registry.workspace_id, ['kitt_runtime'], origin='USER', security_context=security).success
        assert registry.policy.evaluate_tool('kitt_runtime', {'operation': 'process.run'}, origin='USER') == 'ASK'
    finally:
        registry.close()


def test_required_structured_context_cannot_silently_overspend():
    builder = ContextEnvelopeBuilder('turn', max_tokens=8)
    builder.add(ContextKind.REPOSITORY_MAP, {'files': ['file.py'] * 100}, source='repository', trust=ContextTrust.UNTRUSTED_WORKSPACE, stability=ContextStability.TURN, priority=95)
    with pytest.raises(ValueError, match='Required structured'): builder.build()


def test_oversized_tool_schema_keeps_only_complete_definitions():
    builder = ContextEnvelopeBuilder('turn', max_tokens=100)
    definitions = [
        {'type': 'function', 'function': {'name': f'tool_{index}', 'parameters': {'type': 'object'}}}
        for index in range(8)
    ]
    builder.add(
        ContextKind.TOOL_SCHEMA,
        {'definitions': definitions, 'instructions': 'Use tools to do the requested work. ' * 20},
        source='tool-registry', trust=ContextTrust.TRUSTED,
        stability=ContextStability.BUILD, priority=98,
    )
    envelope = builder.build()
    fitted = envelope.segments[0].body_ref
    assert fitted['truncated'] is True
    assert len(fitted['definitions']) < len(definitions)
    assert all(item in definitions for item in fitted['definitions'])


def test_context_budget_reserves_space_for_required_output_contract():
    builder = ContextEnvelopeBuilder('turn', max_tokens=180)
    builder.add(
        ContextKind.SYSTEM_INSTRUCTION, 'system instructions ' * 100,
        source='kitt', trust=ContextTrust.TRUSTED,
        stability=ContextStability.BUILD, priority=100,
    )
    builder.add(
        ContextKind.TOOL_SCHEMA,
        {
            'definitions': [
                {'type': 'function', 'function': {'name': f'tool_{i}', 'parameters': {'type': 'object'}}}
                for i in range(8)
            ],
            'instructions': 'Use available tools. ' * 50,
        },
        source='tool-registry', trust=ContextTrust.TRUSTED,
        stability=ContextStability.BUILD, priority=98,
    )
    builder.add(
        ContextKind.OUTPUT_CONTRACT,
        {'instructions': 'Follow the execution contract. ' * 30, 'planning_mode': False},
        source='run-coordinator', trust=ContextTrust.TRUSTED,
        stability=ContextStability.TURN, priority=97,
    )

    envelope = builder.build()
    by_kind = {segment.kind: segment for segment in envelope.segments}
    assert ContextKind.OUTPUT_CONTRACT in by_kind
    assert by_kind[ContextKind.TOOL_SCHEMA].body_ref['definitions']
    assert sum(segment.token_cost for segment in envelope.segments) <= 180


def test_gateway_grant_reserves_wallet_and_refunds_unused_calls():
    ledger = ExecutionBudgetLedger(ExecutionBudget(max_model_calls=3, max_input_tokens=100, max_output_tokens=100, max_total_tokens=150, max_cost=1, max_duration_ms=1000, max_tool_calls=3, max_subagents=2))
    assert ledger.reserve_model_attempts(max_attempts=3, input_tokens=80) == 3
    with pytest.raises(ExecutionBudgetExceeded): ledger.reserve_model_call()
    assert ledger.gateway_prompt_allowance(100) == 20
    ledger.settle_model_attempts(granted=3, used=1)
    assert ledger.model_calls == 1
    with pytest.raises(ExecutionBudgetExceeded): ledger.settle_model_attempts(granted=1, used=True)


def test_terminal_memory_error_is_never_replayed_or_restarted(tmp_path):
    client = KittMemoryClient(token_path=tmp_path / 'token')
    with patch.object(client, '_call_once', side_effect=KittMemoryUnavailable('post-send timeout')) as call, patch.object(client, '_start_local_service') as start:
        with pytest.raises(KittMemoryUnavailable) as error: client.ping()
        assert error.value.request_id
        assert call.call_count == 1
        start.assert_not_called()


def test_missing_memory_daemon_does_not_wait_for_an_impossible_startup(tmp_path):
    from kitt.memory.shared_client import _MemoryConnectUnavailable
    client = KittMemoryClient(address='127.0.0.1:1', token_path=tmp_path / 'unique-token')
    with patch.object(client, '_call_once', side_effect=_MemoryConnectUnavailable('not connected')) as call, patch.object(client, '_start_local_service', return_value=False), patch('kitt.memory.shared_client.time.sleep') as sleep:
        with pytest.raises(KittMemoryUnavailable) as error:
            client.ping()
        assert error.value.request_id
        assert call.call_count == 1
        sleep.assert_not_called()


def test_read_cursor_roundtrips_long_utf8_lines_and_crlf(tmp_path):
    content = ('á😀' * 200 + '\r\nlast\n').encode('utf-8')
    (tmp_path / 'long.txt').write_bytes(content)
    registry = ToolRegistry(root_dir=str(tmp_path))
    try:
        cursor = 0; output = b''; expected = None
        while True:
            args = {'path': 'long.txt', 'start_byte': cursor, 'max_tokens': 64}
            if expected: args['expected_file_hash'] = expected
            result = registry.execute_tool('read_file', args, enabled_tools=['read_file'])
            assert result.success, result.error
            output += result.output.encode('utf-8'); expected = result.metadata['full_file_hash']
            cursor = result.metadata['next_start_byte']
            if cursor is None: break
        assert output == content
        (tmp_path / 'long.txt').write_text('changed')
        assert not registry.execute_tool('read_file', {'path': 'long.txt', 'start_byte': 0, 'expected_file_hash': expected}, enabled_tools=['read_file']).success
    finally: registry.close()


def test_cancel_unblocks_a_stalled_http_body_without_waiting_for_read_timeout():
    started = threading.Event(); release = threading.Event(); finished = threading.Event(); errors = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200); self.end_headers(); self.wfile.flush(); release.wait(3)
        def log_message(self, *args): pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    token = TransportCancellation()
    def read():
        try:
            with cancellation_scope(token), secure_urlopen(f'http://127.0.0.1:{server.server_port}', timeout=30) as response:
                started.set(); response.readline()
        except Exception as exc: errors.append(exc)
        finally: finished.set()
    thread = threading.Thread(target=read, daemon=True); thread.start()
    try:
        assert started.wait(2)
        token.cancel(); assert finished.wait(1)
        assert errors and isinstance(errors[0], TransportCancelled)
    finally:
        release.set(); server.shutdown(); server.server_close(); thread.join(1)


def test_one_shot_transport_does_not_replay_a_stale_pooled_post(monkeypatch):
    import http.client
    import urllib.error
    import urllib.request

    from kitt.adapters.providers import http_security

    connection = Mock(sock=None)
    connection.request.side_effect = BrokenPipeError("stale pooled connection")
    monkeypatch.setattr(http_security._HTTP_POOL, "acquire", lambda _pool_key: connection)

    class NeverDial(http.client.HTTPConnection):
        def __init__(self, *args, **kwargs):
            pytest.fail("Stale advisor POST was replayed")

    req = urllib.request.Request("http://fixture.invalid/v1/chat/completions", data=b"{}")
    req.timeout = 2
    cancellation = TransportCancellation(allow_connection_replay=False)
    with cancellation_scope(cancellation), pytest.raises(urllib.error.URLError, match="stale pooled connection"):
        http_security._pooled_do_open(
            urllib.request.HTTPHandler(), NeverDial, req, local_only=False, cancellable=True,
        )
    connection.request.assert_called_once()
    connection.close.assert_called_once()
