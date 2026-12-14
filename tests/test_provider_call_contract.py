from __future__ import annotations

from functools import partial
import gc
import inspect
from unittest.mock import patch
import weakref

from kitt.adapters.providers import call_contract as contracts


def test_bound_methods_resolve_once_without_retaining_client():
    class Client:
        def chat(self, messages, *, usage_callback=None):
            return messages

    clients = [Client(), Client()]
    reference = weakref.ref(clients[0])
    with patch.object(contracts.inspect, "signature", wraps=inspect.signature) as reflect:
        for _ in range(10):
            for client in clients:
                contract = contracts.call_contract(client.chat)
                assert contract.filter_kwargs({"usage_callback": 1, "unsupported": 2}) == {"usage_callback": 1}
                assert not contract.accepts_keyword("self")
        assert reflect.call_count == 1
        reflect.reset_mock()  # The spy's call arguments themselves retain bound methods.
    del clients[0]
    gc.collect()
    assert reference() is None
    assert contracts.call_contract(Client.chat).accepts_keyword("self")


def test_callable_instances_partials_and_replaced_methods_have_separate_contracts():
    class Client:
        __hash__ = None

        def __call__(self, messages, *, session_key=None):
            pass

    client = Client()
    assert contracts.call_contract(client).accepts_keyword("session_key")
    assert not contracts.call_contract(client).accepts_keyword("usage_callback")
    assert contracts.call_contract(partial(lambda *, usage_callback=None: None)).accepts_keyword("usage_callback")
    client.chat = lambda messages, *, usage_callback=None: None
    assert contracts.call_contract(client.chat).accepts_keyword("usage_callback")
    client.chat = lambda messages, *, session_key=None: None
    assert not contracts.call_contract(client.chat).accepts_keyword("usage_callback")


def test_variadic_and_unknown_signatures_preserve_callbacks():
    def variadic(**kwargs):
        pass

    class Unknown:
        @property
        def __signature__(self):
            raise ValueError("opaque native callable")

        def __call__(self, **kwargs):
            pass

    values = {"attempt_callback": object(), "usage_callback": object()}
    for function in (variadic, Unknown()):
        assert contracts.call_contract(function).filter_kwargs(values) is values
        assert contracts.call_contract(function).accepts_keyword("attempt_callback")


def test_positional_only_parameters_are_not_advertised_as_keywords():
    def client(messages, /, *, session_key=None):
        pass

    contract = contracts.call_contract(client)
    assert contract.filter_kwargs({"messages": [], "session_key": "session"}) == {"session_key": "session"}


def test_cache_is_bounded_and_does_not_retain_callable_instances():
    class Client:
        def __call__(self, **kwargs):
            pass

    instances = [Client() for _ in range(200)]
    references = [weakref.ref(instance) for instance in instances]
    for instance in instances:
        contracts.call_contract(instance)
    assert len(contracts._contracts) <= 128
    del instance
    instances.clear()
    gc.collect()
    assert all(reference() is None for reference in references)
