"""Settings API endpoints — generation presets and builtins."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from webauth.ports import AuthenticatedUser

from songmaker_cli.agent.mcp import Exclusion, ToolEffect, agent_tool, exclude_route
from songmaker_cli.api_helpers import gen_params_to_json
from songmaker_cli.api_models import (
    GenerationDefaultsRequest,
    PresetCreateRequest,
    PresetResponse,
    PresetUpdateRequest,
    RateLimitItem,
    RateLimitsResponse,
    RateLimitUpdateRequest,
    StatusResponse,
)
from songmaker_cli.api_models.release import ReleaseInfo
from songmaker_cli.api_models.settings import (
    AvailableModelResponse,
    CowriterSettingsRequest,
    CowriterSettingsResponse,
    DefaultConfigRequest,
    DefaultConfigResponse,
    ThemeSettings,
)
from songmaker_cli.app_context import AppContext, get_app_context, get_db_session
from songmaker_cli.auth_dependencies import get_current_user, require_admin
from songmaker_cli.config import (
    get_builtin_defaults,
    load_generation_defaults,
    save_generation_defaults,
)
from songmaker_cli.constants import (
    VALID_BUILTIN_CONFIGS,
    AuditAction,
    ResourceType,
)
from songmaker_cli.db.queries.auth import (
    get_user,
    get_user_theme,
    record_audit,
    require_user,
    set_user_theme,
)
from songmaker_cli.db.queries.rate_limits import (
    get_all_global_rate_limits,
    upsert_rate_limit_setting,
)
from songmaker_cli.db.queries.settings import (
    TailTokenBudgetOutOfRangeError,
    create_preset,
    delete_preset,
    effective_default_config,
    get_cowriter_tail_token_budget,
    get_preset,
    list_active_models,
    list_all_models,
    list_presets,
    list_shared_presets,
    name_exists,
    set_cowriter_tail_token_budget,
    set_default_preset,
    toggle_model,
    update_preset,
)
from songmaker_cli.refusals import Refusal
from songmaker_cli.settings import get_settings

router = APIRouter()

PRESET_NAME_EXISTS_DETAIL = "A preset with that name already exists"


def _preset_not_found() -> Refusal:
    return Refusal(404, "presetRefusal.notFound")


_GET_GENERATION_BUILTINS_DESCRIPTION = (
    "Read the built-in generation parameter defaults of every model."
)


# The generation settings routes answer bare mode-keyed maps, not response models:
# a model sends every unset knob as null, and the page spreads saved defaults over
# the builtins.
@router.get(
    "/settings/generation-builtins",
    description=_GET_GENERATION_BUILTINS_DESCRIPTION,
    openapi_extra=agent_tool(name="get_generation_builtins", effect=ToolEffect.READ_ONLY),
)
def api_get_builtins(
    _user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, dict[str, object]]:
    return get_builtin_defaults()


_GET_GENERATION_DEFAULTS_DESCRIPTION = (
    "Read the generation parameter defaults every member gets per model."
)


@router.get(
    "/settings/generation-defaults",
    description=_GET_GENERATION_DEFAULTS_DESCRIPTION,
    openapi_extra=agent_tool(name="get_generation_defaults", effect=ToolEffect.READ_ONLY),
)
def api_get_generation_defaults(
    _user: AuthenticatedUser = Depends(get_current_user),
    ctx: AppContext = Depends(get_app_context),
) -> dict[str, dict[str, object]]:
    return load_generation_defaults(ctx.db, ctx.data_dir)


@router.put("/settings/generation-defaults", openapi_extra=exclude_route(Exclusion.ADMIN))
def api_set_generation_defaults(
    req: GenerationDefaultsRequest,
    _admin: AuthenticatedUser = Depends(require_admin),
    ctx: AppContext = Depends(get_app_context),
) -> dict[str, dict[str, object]]:
    data = {mode: gen_params_to_json(params) or {} for mode, params in req.root.items()}
    save_generation_defaults(ctx.db, data)
    return data


_LIST_PRESETS_DESCRIPTION = (
    "List the person's own generation presets and the presets shared with every member."
)


@router.get(
    "/settings/presets",
    description=_LIST_PRESETS_DESCRIPTION,
    openapi_extra=agent_tool(name="list_presets", effect=ToolEffect.READ_ONLY),
)
def api_list_presets(
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> list[PresetResponse]:
    own = list_presets(session, user.id)
    shared = list_shared_presets(session)
    return [PresetResponse.from_orm(p) for p in [*own, *shared]]


_CREATE_PRESET_DESCRIPTION = "Save a generation preset for the person under a name and model."


@router.post(
    "/settings/presets",
    description=_CREATE_PRESET_DESCRIPTION,
    openapi_extra=agent_tool(name="create_preset", effect=ToolEffect.SIDE_EFFECTING),
    responses={
        400: {"description": "Requested model is not available"},
        409: {"description": PRESET_NAME_EXISTS_DETAIL},
    },
)
def api_create_preset(
    req: PresetCreateRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> PresetResponse:
    active_ids = {m.id for m in list_active_models(session)}
    if req.model_mode not in active_ids:
        raise Refusal(400, "settingsRefusal.modelUnavailable", mode=req.model_mode)
    if name_exists(session, user.id, req.model_mode, req.name):
        raise Refusal(409, "presetRefusal.nameTaken")
    preset = create_preset(
        session,
        name=req.name,
        model_mode=req.model_mode,
        params=gen_params_to_json(req.params) or {},
        user_id=user.id,
        is_default=req.is_default,
    )
    record_audit(session, user.id, AuditAction.CREATE, ResourceType.PRESET, preset.id, req.name)
    session.commit()
    return PresetResponse.from_orm(preset)


@router.put(
    "/settings/presets/{preset_id}",
    description="Change the name, parameters or default flag of one of the person's presets.",
    responses={
        404: {"description": "Preset does not exist"},
        409: {"description": PRESET_NAME_EXISTS_DETAIL},
    },
    openapi_extra=agent_tool(name="update_preset", effect=ToolEffect.SIDE_EFFECTING),
)
def api_update_preset(
    preset_id: str,
    req: PresetUpdateRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> PresetResponse:
    preset = get_preset(session, preset_id, user.id)
    if not preset:
        raise _preset_not_found()
    if req.name is not None and req.name != preset.name:
        if name_exists(session, user.id, preset.model_mode, req.name):
            raise Refusal(409, "presetRefusal.nameTaken")
    params_dict = gen_params_to_json(req.params) if req.params is not None else None
    update_preset(session, preset, name=req.name, params=params_dict, is_default=req.is_default)
    session.commit()
    return PresetResponse.from_orm(preset)


@router.delete(
    "/settings/presets/{preset_id}",
    responses={404: {"description": "Preset does not exist"}},
    openapi_extra=exclude_route(Exclusion.FINAL_DELETION),
)
def api_delete_preset(
    preset_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> StatusResponse:
    if not delete_preset(session, preset_id, user.id):
        raise _preset_not_found()
    record_audit(session, user.id, AuditAction.DELETE, ResourceType.PRESET, preset_id)
    session.commit()
    return StatusResponse()


_SET_DEFAULT_PRESET_DESCRIPTION = "Make one of the person's own presets the default for its model."


@router.post(
    "/settings/presets/{preset_id}/set-default",
    description=_SET_DEFAULT_PRESET_DESCRIPTION,
    openapi_extra=agent_tool(name="set_default_preset", effect=ToolEffect.SIDE_EFFECTING),
    responses={404: {"description": "Preset does not exist"}},
)
def api_set_default_preset(
    preset_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> PresetResponse:
    preset = get_preset(session, preset_id, user.id)
    if not preset:
        raise _preset_not_found()
    set_default_preset(session, preset)
    session.commit()
    return PresetResponse.from_orm(preset)


# ── Available models ───────────────────────────────────────────────


def build_model_response(model) -> AvailableModelResponse:
    from songmaker_cli.acestep_capabilities import ACESTEP_PROFILES
    from songmaker_cli.api_models.settings import ModelCapabilities
    from songmaker_cli.config import get_builtin_defaults

    builtin_defaults = get_builtin_defaults()
    if model.id not in builtin_defaults or model.id not in ACESTEP_PROFILES:
        msg = (
            f"Model '{model.id}' is registered in the database but missing "
            f"from get_builtin_defaults()/ACESTEP_PROFILES. "
            f"Add it to BUILTIN_DEFAULTS and ACESTEP_PROFILES, or remove the "
            f"row from available_models."
        )
        raise RuntimeError(msg)
    profile = ACESTEP_PROFILES[model.id]
    capabilities = ModelCapabilities(
        defaults=builtin_defaults[model.id],
        max_inference_steps=profile.max_inference_steps(),
        hidden_params=profile.hidden_param_names(),
    )
    return AvailableModelResponse(
        id=model.id, is_active=model.is_active, capabilities=capabilities,
    )


_LIST_MODELS_DESCRIPTION = "List the generation models a member may use."


@router.get(
    "/settings/models",
    description=_LIST_MODELS_DESCRIPTION,
    openapi_extra=agent_tool(name="list_models", effect=ToolEffect.READ_ONLY),
)
def api_list_active_models(
    _user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> list[AvailableModelResponse]:
    models = list_active_models(session)
    return [build_model_response(m) for m in models]


@router.get("/settings/models/all", openapi_extra=exclude_route(Exclusion.ADMIN))
def api_list_all_models(
    _admin: AuthenticatedUser = Depends(require_admin),
    session: Session = Depends(get_db_session),
) -> list[AvailableModelResponse]:
    models = list_all_models(session)
    return [build_model_response(m) for m in models]


@router.put(
    "/settings/models/{model_id}",
    responses={404: {"description": "Model does not exist"}},
    openapi_extra=exclude_route(Exclusion.ADMIN),
)
def api_toggle_model(
    model_id: str,
    active: bool,
    admin: AuthenticatedUser = Depends(require_admin),
    session: Session = Depends(get_db_session),
) -> AvailableModelResponse:
    model = toggle_model(session, model_id, active)
    if not model:
        raise Refusal(404, "modelRefusal.notFound")
    record_audit(
        session, admin.id, AuditAction.UPDATE, ResourceType.MODEL,
        model_id, f"active={active}",
    )
    session.commit()
    return AvailableModelResponse(id=model.id, is_active=model.is_active)


# ── Theme ──────────────────────────────────────────────────────────


_GET_THEME_DESCRIPTION = "Read the person's colour theme setting."


@router.get(
    "/settings/theme",
    description=_GET_THEME_DESCRIPTION,
    openapi_extra=agent_tool(name="get_theme", effect=ToolEffect.READ_ONLY),
)
def api_get_theme(
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> ThemeSettings:
    return ThemeSettings(theme=get_user_theme(session, user.id))


@router.put(
    "/settings/theme",
    description="Set the person's colour theme.",
    openapi_extra=agent_tool(name="set_theme", effect=ToolEffect.SIDE_EFFECTING),
)
def api_set_theme(
    req: ThemeSettings,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> ThemeSettings:
    set_user_theme(session, user.id, req.theme)
    session.commit()
    return req


# ── Default generation config ──────────────────────────────────────


_GET_DEFAULT_CONFIG_DESCRIPTION = "Read the person's effective default generation config."


@router.get(
    "/settings/default-config",
    description=_GET_DEFAULT_CONFIG_DESCRIPTION,
    openapi_extra=agent_tool(name="get_default_config", effect=ToolEffect.READ_ONLY),
)
def api_get_default_config(
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> DefaultConfigResponse:
    db_user = get_user(session, user.id)
    return DefaultConfigResponse(
        config=effective_default_config(session, db_user) if db_user else None,
    )


@router.put(
    "/settings/default-config",
    description=(
        "Set the person's default generation configuration: a built-in or one of their presets."
    ),
    responses={
        400: {"description": "Default configuration is invalid"},
    },
    openapi_extra=agent_tool(name="set_default_config", effect=ToolEffect.SIDE_EFFECTING),
)
def api_set_default_config(
    req: DefaultConfigRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> DefaultConfigResponse:
    if req.config is not None and req.config not in VALID_BUILTIN_CONFIGS:
        preset = get_preset(session, req.config, user.id)
        if not preset:
            from songmaker_cli.db.queries.settings import list_shared_presets as _shared
            shared_ids = {p.id for p in _shared(session)}
            if req.config not in shared_ids:
                raise Refusal(400, "settingsRefusal.invalidDefaultConfig")
    db_user = require_user(session, user.id)
    db_user.default_generation_config = req.config
    record_audit(
        session, user.id, AuditAction.UPDATE, ResourceType.DEFAULT_CONFIG,
        detail=req.config or "inherit",
    )
    session.commit()
    return DefaultConfigResponse(config=req.config)


# ── Release ──────────────────────────────────────────────────────


_GET_RELEASE_DESCRIPTION = "Read which release of the app is running."


@router.get(
    "/release",
    description=_GET_RELEASE_DESCRIPTION,
    openapi_extra=agent_tool(name="get_release", effect=ToolEffect.READ_ONLY),
)
def api_release(_user: AuthenticatedUser = Depends(get_current_user)) -> ReleaseInfo:
    return ReleaseInfo.from_settings(get_settings())


def _cowriter_response(session: Session) -> CowriterSettingsResponse:
    return CowriterSettingsResponse(
        tail_token_budget=get_cowriter_tail_token_budget(session),
    )


_GET_COWRITER_SETTINGS_DESCRIPTION = "Read the co-writer settings every member sees."


@router.get(
    "/settings/cowriter",
    description=_GET_COWRITER_SETTINGS_DESCRIPTION,
    openapi_extra=agent_tool(name="get_cowriter_settings", effect=ToolEffect.READ_ONLY),
)
def api_get_cowriter_settings(
    _user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> CowriterSettingsResponse:
    return _cowriter_response(session)


@router.put(
    "/settings/cowriter",
    responses={422: {"description": "The tail token budget is out of range or a field is unknown"}},
    openapi_extra=exclude_route(Exclusion.ADMIN),
)
def api_set_cowriter_settings(
    req: CowriterSettingsRequest,
    admin: AuthenticatedUser = Depends(require_admin),
    session: Session = Depends(get_db_session),
) -> CowriterSettingsResponse:
    try:
        set_cowriter_tail_token_budget(session, req.tail_token_budget)
    except TailTokenBudgetOutOfRangeError as exc:
        raise Refusal(
            422, "settingsRefusal.tailBudgetRange",
            minimum=str(exc.minimum), maximum=str(exc.maximum),
        ) from exc
    record_audit(
        session, admin.id, AuditAction.UPDATE, ResourceType.COWRITER,
        detail=f"tail_token_budget={req.tail_token_budget}",
    )
    session.commit()
    return _cowriter_response(session)




# ── Rate limits ────────────────────────────────────────────────────

def _get_env_defaults() -> dict[str, int]:
    """Snapshot of the per-user rate-limit defaults from Settings."""
    from songmaker_cli.constants import (
        SETTING_GENERATION_RATE_LIMIT,
        SETTING_MAX_QUEUE_DEPTH,
        SETTING_MAX_USER_ACTIVE_JOBS,
        SETTING_SCORING_RATE_LIMIT,
    )
    settings = get_settings()
    return {
        SETTING_GENERATION_RATE_LIMIT: settings.generation_rate_limit_user,
        SETTING_SCORING_RATE_LIMIT: settings.scoring_rate_limit_user,
        SETTING_MAX_QUEUE_DEPTH: settings.max_queue_depth,
        SETTING_MAX_USER_ACTIVE_JOBS: settings.max_user_active_jobs,
    }


@router.get("/settings/rate-limits", openapi_extra=exclude_route(Exclusion.ADMIN))
def api_get_rate_limits(
    _admin: AuthenticatedUser = Depends(require_admin),
    session: Session = Depends(get_db_session),
) -> RateLimitsResponse:
    env_defaults = _get_env_defaults()
    db_globals = {s.setting_key: s for s in get_all_global_rate_limits(session)}
    items = []
    for key, env_val in env_defaults.items():
        if key in db_globals:
            items.append(RateLimitItem.from_orm(db_globals[key]))
        else:
            items.append(RateLimitItem(setting_key=key, value=env_val))
    return RateLimitsResponse(settings=items)


@router.put(
    "/settings/rate-limits",
    responses={400: {"description": "Rate-limit setting or value is invalid"}},
    openapi_extra=exclude_route(Exclusion.ADMIN),
)
def api_update_rate_limits(
    req: RateLimitUpdateRequest,
    admin: AuthenticatedUser = Depends(require_admin),
    session: Session = Depends(get_db_session),
) -> RateLimitsResponse:
    invalid = set(req.settings.keys()) - _get_env_defaults().keys()
    if invalid:
        raise Refusal(400, "settingsRefusal.unknownKeys", keys=str(sorted(invalid)))
    for key, value in sorted(req.settings.items()):
        if value < 0:
            raise Refusal(400, "settingsRefusal.negativeValue", key=key)
        upsert_rate_limit_setting(session, key, value)
    record_audit(session, admin.id, AuditAction.UPDATE, ResourceType.RATE_LIMITS, detail="global")
    session.commit()
    return api_get_rate_limits(_admin=admin, session=session)
