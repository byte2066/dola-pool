"""仅展示豆包原短信窗口明确要求的新设备扫码验证。验证与续登均由官网完成。"""
import base64
import time

from .. import doubao_login as official


# 不读取二维码内容、身份信息或验证票据。只返回固定状态或唯一可见的码图元素，
# 排除普通登录入口、头像、页面其他二维码以及已遮挡的旧码。
_PANEL = r"""refresh => {
  if (location.origin !== 'https://www.doubao.com') return null;
  const visible = e => e.checkVisibility({visibilityProperty:true, opacityProperty:true})
    && e.getBoundingClientRect().width > 0;
  const titles = [...document.querySelectorAll('main h1')].filter(e =>
    visible(e) && /^(新设备登录验证|请完成身份验证|扫码验证)$/.test(e.innerText.trim()));
  if (titles.length !== 1) return null;
  const panel = titles[0].closest('main');
  const text = panel.innerText.replace(/\s/g, '');
  if (!/使用已登录.*设备扫码|使用原设备扫码/.test(text)) return null;
  if (/扫码成功|已扫描|等待确认|请在手机上确认/.test(text)) return 'scanned';
  if (/二维码(已)?(失效|过期)/.test(text)) {
    const buttons = [...panel.querySelectorAll('button:enabled, [role=button]:not([aria-disabled=true])')].filter(e =>
      visible(e) && /^(二维码(已)?(失效|过期))?(点击刷新|刷新二维码)$/.test(e.innerText.replace(/\s/g, '')));
    if (refresh && buttons.length === 1) buttons[0].click();
    return 'expired';
  }
  const images = [...panel.querySelectorAll('img,canvas,svg')].filter(e => {
    if (!visible(e) || (e.tagName === 'IMG' && (!e.complete || !e.naturalWidth))) return false;
    const r = e.getBoundingClientRect();
    if (r.width < 150 || r.width > 320 || Math.abs(r.width-r.height) > 2) return false;
    const hit = document.elementFromPoint(r.left+r.width/2,r.top+r.height/2);
    return e.contains(hit) || hit === e.parentElement;
  });
  return images.length === 1 ? images[0] : 'loading';
}"""

_MESSAGES = {
    "loading": "正在获取豆包新设备验证二维码",
    "scan": "请用已登录该账号的豆包 App 扫码，确认在本服务登录",
    "scanned": "已扫码，请在手机上确认登录",
    "expired": "二维码已失效，正在等待官网更新",
    "checking": "正在等待豆包完成登录验证",
}


async def _read_panel(page, *, refresh):
    target = await page.evaluate_handle(_PANEL, refresh)
    try:
        image = target.as_element()
        if image is None:
            return await target.json_value(), None
        # 仅截取已定位的码图，不截取整张弹窗，不写文件。
        raw = await image.screenshot(type="png", timeout=1800)
        if not raw or len(raw) > official.MAX_QR_BYTES:
            return "loading", None
        return "scan", "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
    finally:
        await target.dispose()


class PhoneMfa:
    def __init__(self, control):
        self.control = control
        self.state = self.image = self.expires_at = None

    def _publish(self, state, image=None):
        if (state, image) == (self.state, self.image):
            return
        if self.control.phone_trace and state != self.state:
            self.control.phone_trace.record("phone_mfa", state=state)
        self.state, self.image = state, image
        self.control.update(phase="waiting_user", stage=_MESSAGES[state], phone_mfa=state,
                            mfa_expires_at=self.expires_at, qr_image=image,
                            qr_updated_at=time.time() if image else None)

    async def poll(self, page):
        try:
            state, image = await _read_panel(page, refresh=self.state != "expired")
        except Exception:
            # 官网页面更新时，已定位的码图可能在截图前被移除。先撤下旧图。
            if self.image:
                self._publish("checking")
            raise
        if not state and not self.state:
            return False
        first = self.state is None
        if first:
            self.expires_at = time.time() + official.LOGIN_SECONDS
        self._publish(state or "checking", image)
        return first

    def clear(self):
        if self.state:
            self.state = self.image = None
            self.control.update(phone_mfa=None, mfa_expires_at=None, qr_image=None, qr_updated_at=None)
