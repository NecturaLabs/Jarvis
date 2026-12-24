"""The client of the model server, as the config names it, and why there may be none."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from jarvis import efforts, replyguard
from jarvis.model import StrataModel
from jarvis_host import modes as mode_state
from jarvis_host import ramguard, services
from jarvis_host.services import StrataSetupError, read_run_config

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.config import Config
    from jarvis.model import ModelStatus


class SetupError(Exception):
    """Something setup provides is missing."""


def strata_model(config: Config, key: str) -> StrataModel:
    """Return the client for this config's Strata server, knowing its model file when set."""
    endpoint = config.model.model_copy(update={"base_url": config.model_base_url()})
    if config.strata.mode == "remote":
        return StrataModel(
            endpoint,
            key,
            remote=True,
            tls_ca=config.strata.tls_ca if config.strata.tls_ca != Path() else None,
        )
    try:
        run = read_run_config(config)
    except StrataSetupError:  # no usable run config: the server cannot start, `doctor` says why
        model_file, tokenizer = Path(), None
    else:
        model_file, tokenizer = run.model, run.tokenizer
    return StrataModel(
        endpoint,
        key,
        model_file=model_file if model_file != Path() else None,
        ram_guard=lambda file: ramguard.server_verdict(file, config.strata),
        logit_bias=replyguard.opener_bias(tokenizer),
        efforts=efforts.routing_in(tokenizer),
    )


def mode_model(config: Config, key: str) -> StrataModel:
    """Return the model server's client for a Jarvis that changes modes.

    It talks to the server as the normal mode sets it, and knows the model file of the mode
    Jarvis is in now: a missing file is named rightly in coding mode too.
    """
    if config.strata.mode == "remote":
        return strata_model(config, key)
    clients = {
        mode: strata_model(mode_state.effective(config, mode), key) for mode in mode_state.MODES
    }
    return replace(
        strata_model(config, key),
        file_of=lambda: clients[mode_state.current()].model_file,
        bias_of=lambda: clients[mode_state.current()].logit_bias,
        efforts_of=lambda: clients[mode_state.current()].efforts,
    )


def with_remote_metadata(config: Config, status: ModelStatus) -> Config:
    """Apply advertised capabilities in memory. Missing fields keep the client's settings."""
    strata: dict[str, object] = {}
    if status.context is not None:
        strata["context"] = status.context
    if status.pictures is not None:
        strata["remote_pictures"] = status.pictures
    return config.model_copy(
        update={
            "strata": config.strata.model_copy(update=strata),
            "model": config.model.model_copy(update={"model": status.name or config.model.model}),
        }
    )


def chosen_model(
    config: Config, model_off: Callable[[], bool] | None = None
) -> tuple[Config, StrataModel]:
    """Return the client of the model server, and the config with what that server says of itself.

    `model_off` says whether the server here was turned off, in whichever mode, so that a request
    can say so.

    Raises:
        SetupError: the server's API key is missing or cannot be read.
    """
    key_file = services.key_file(config)
    try:
        key = services.read_key(config)
    except OSError, ValueError:
        raise SetupError(services.said("key_unread", path=key_file)) from None
    if not key:
        setup_command = "jarvisctl setup"
        if config.strata.mode == "remote":
            setup_command += " --remote <url>"
        raise SetupError(services.said("no_api_key", path=key_file, command=setup_command))
    model = mode_model(config, key)
    if model.remote:
        config = with_remote_metadata(config, model.probe())
        model = replace(model, config=model.config.model_copy(update={"model": config.model.model}))
    if model_off is not None and not model.remote:
        model = replace(model, server_off=model_off)
    return config, model
