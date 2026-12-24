"""Validate explicit proxy selections and bind them before account initialization."""
from dola_pool.network import proxy_store


def validate_proxy_ids(ids, *, site=None):
    selected = list(dict.fromkeys(ids or []))
    for proxy_id in selected:
        info = proxy_store.get_proxy(proxy_id)
        if not info or not info.get("enabled"):
            raise ValueError("所选代理不存在或已停用，请刷新代理列表")
        if site and info.get("site_scope", "dola") != site:
            raise ValueError("代理与账号平台不匹配，豆包请选择国内代理，Dola 请选择海外代理")
    return selected


def bind_selected_proxy(name, proxy_id, *, site=None):
    if not proxy_id:
        return
    validate_proxy_ids([proxy_id], site=site)
    options = {"site": site} if site else {}
    proxy_store.set_account_proxy(name, proxy_id, **options)
    # Allocate dynamic/extract sessions before the first browser or verification request.
    try:
        url = proxy_store.proxy_url_for(name, **options)
    except RuntimeError as exc:
        raise ValueError(str(exc)) from None
    info = proxy_store.get_account_proxy(name)
    if not info or not url:
        raise ValueError("所选代理当前不可用，未开始登录或验证")
    if info.get("mode") == "extract":
        session = proxy_store.get_session(name) or {}
        if not session.get("node_id"):
            raise ValueError("所选节点池没有可用节点，未开始登录或验证")
