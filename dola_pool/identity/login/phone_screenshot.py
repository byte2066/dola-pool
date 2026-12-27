"""仅在短信登录页失败时截取脱敏视口。原始画面不出浏览器、不落盘。"""
import asyncio
import os
import re

from dola_pool.network import proxy_store

# 截图时隐藏原始文字、媒体、伪元素及背景图。只在原位置展示命中的安全短语。
# 不使用整页原文或 OCR，验证码分格、自动填充、头像和二维码都不能透出。
_LABELS = (
    "手机号登录", "扫码登录", "验证码登录", "登录或注册", "登录/注册", "欢迎使用豆包", "请输入手机号",
    "请输入验证码", "短信验证码", "请输入短信验证码", "验证码已发送", "已发送至", "下一步", "登录",
    "发送验证码", "获取验证码", "返回", "我知道了", "继续", "确定", "重试", "取消", "帮助",
)
_PREPARE = """([labels, css]) => {
  if (document.getElementById('dola-private-labels') || document.querySelector('[data-dola-private]')) return null;
  const overlay = document.createElement('div');
  overlay.id = 'dola-private-labels';
  const roots = document.querySelectorAll(
    '[data-testid=login_content],[role=dialog],[role=alert],[role=status],[aria-live],'
    + '[class*=toast i],[class*=error i],[class*=notice i],[class*=message i]');
  const seen = new Set();
  labels.sort((a,b) => b.length-a.length);
  for (const root of roots) {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    while (walker.nextNode() && seen.size < 500) {
      const node = walker.currentNode, parent = node.parentElement;
      if (seen.has(node) || parent.closest('input,textarea,[contenteditable],[data-testid=code_input]')) continue;
      seen.add(node);
      const style = getComputedStyle(parent);
      if (style.visibility !== 'visible' || !parent.getClientRects().length) continue;
      const text = node.textContent.trim().slice(0,512);
      const label = labels.find(h => text.includes(h));
      if (!label) continue;
      const range = document.createRange();
      range.selectNodeContents(node);
      const r = range.getBoundingClientRect();
      if (!r.width || !r.height) continue;
      const span = document.createElement('span');
      span.textContent = label;
      Object.assign(span.style, {position:'fixed',left:r.left+'px',top:r.top+'px',
        fontSize:style.fontSize,fontWeight:style.fontWeight,color:style.color,
        lineHeight:style.lineHeight,whiteSpace:'nowrap',pointerEvents:'none'});
      overlay.append(span);
    }
  }
  // 自定义组件内部样式和图片不可控，隐藏整个组件。
  for (const e of document.querySelectorAll('body *')) {
    if (e.shadowRoot) e.setAttribute('data-dola-private','');
  }
  document.body.append(overlay);
  const style = document.createElement('style');
  style.id = 'dola-private-css';
  style.textContent = css;
  document.head.append(style);
  // 官网个别元素有更高优先级的文字填充色或背景。单独遮住这些元素后仍执行全页检查。
  for (const e of document.querySelectorAll('body *')) {
    if (overlay.contains(e) || !e.getClientRects().length) continue;
    const s = getComputedStyle(e);
    if (s.webkitTextFillColor !== 'rgba(0, 0, 0, 0)' || s.backgroundImage !== 'none' ||
        s.textShadow !== 'none') e.setAttribute('data-dola-private','');
  }
  return overlay.childElementCount;
}"""
_STYLE = """
*, *::before, *::after {
  transition: none !important;
  -webkit-text-fill-color: transparent !important; -webkit-text-stroke: 0 !important;
  text-shadow: none !important; background-image: none !important; border-image: none !important;
  list-style-image: none !important; mask-image: none !important;
}
*::before,*::after {content:none !important}
[data-dola-private], img, picture, canvas, video, svg, iframe, object, embed, input, textarea, select, [contenteditable],
[data-testid=code_input], [data-testid*=qrcode], [class*=qrcode i], [class*=captcha i] {
  visibility:hidden !important; opacity:0 !important;
}
#dola-private-labels {position:fixed!important; inset:0!important; pointer-events:none!important;
  z-index:2147483647!important}
#dola-private-labels > span {-webkit-text-fill-color:currentColor!important}
"""
# 若站点策略阻止样式生效、页面跳转或原文可见，放弃这次截图。
_MASKED = """() => {
  const layer = document.getElementById('dola-private-labels');
  if (!layer || getComputedStyle(layer).position !== 'fixed') return false;
  const hidden = 'img,picture,video,svg,canvas,iframe,embed,object,input,textarea,select,[contenteditable]';
  return Array.from(document.querySelectorAll('body,body *')).every(e => {
    if (layer.contains(e) || !e.getClientRects().length) return true;
    const s = getComputedStyle(e);
    return s.visibility === 'hidden' || s.display === 'none' ||
      (!e.matches(hidden) && !e.shadowRoot && s.webkitTextFillColor === 'rgba(0, 0, 0, 0)' &&
       s.backgroundImage === 'none' && s.textShadow === 'none');
  });
}"""
_RESTORE = """() => {
  document.getElementById('dola-private-labels')?.remove();
  document.getElementById('dola-private-css')?.remove();
  for (const e of document.querySelectorAll('[data-dola-private]')) e.removeAttribute('data-dola-private');
}"""
_PNG = b"\x89PNG\r\n\x1a\n"


def _path(attempt, index=0):
    if not re.fullmatch("[a-f0-9]{32}", attempt or ""):
        raise ValueError("invalid attempt")
    directory = proxy_store.DB_PATH.parent / "phone_diagnostics"
    if directory.is_symlink():
        raise OSError("invalid directory")
    if type(index) is not int or index < 0:
        raise ValueError("invalid screenshot index")
    return directory / (attempt + (f"-{index}" if index else "") + ".png")


async def capture(page, attempt, hints, index=0):
    if not page.url.startswith("https://www.doubao.com/"):
        return "no_document"
    # 错码后原窗口要继续输入，连截图超时也必须撤下遮罩。
    try:
        async with asyncio.timeout(2.5):
            labels = await page.evaluate(_PREPARE, [list(hints) + list(_LABELS), _STYLE])
            if labels is None or not await page.evaluate(_MASKED):
                return "mask_failed"
            png = await page.screenshot(type="png", style=_STYLE, timeout=1800, scale="css")
            if not await page.evaluate(_MASKED):
                return "mask_changed"
    finally:
        if not page.is_closed():
            await asyncio.wait_for(page.evaluate(_RESTORE), 1)
    if not png.startswith(_PNG) or len(png) > 4 * 1024 * 1024:
        return "unavailable"
    path = _path(attempt, index)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(png)
    except OSError:
        path.unlink(missing_ok=True)
        raise
    return "saved" if labels else "layout_only"


def read_screenshot(job):
    retry = (job.get("status") == "running" and job.get("phase") == "waiting_user"
             and job.get("code_retry") and job.get("challenge"))
    if (job.get("method") != "phone" or (job.get("status") != "failed" and not retry) or job.get("revoked")
            or job.get("screenshot") not in ("saved", "layout_only")):
        return None
    try:
        path = _path(job.get("job_id"), job.get("screenshot_index", 0))
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
            return None
        with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb") as stream:
            data = stream.read()
        return data if data.startswith(_PNG) else None
    except (OSError, ValueError):
        return None
