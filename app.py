#!/usr/bin/env python3
# -*- coding: utf-8 -*-

# 依赖：os/re/sys/time 基础库，requests 取出口 IP，subprocess 调 xdotool 点击验证码，
# seleniumbase 驱动浏览器。
# 旧登录方式相关的 json / urllib 已随代码删除。
# datetime 用于日期合理性校验（_is_plausible_date），勿删。
import os, re, sys, time, random, requests, subprocess
from datetime import datetime
from seleniumbase import SB

# 环境变量配置(可以直接私库在双引号里填写)
EMAIL         = os.environ.get("EMAIL") or ""           # 登录邮箱,同时也是通知用的账户标识
PASSWORD      = os.environ.get("PASSWORD") or ""        # bot-hosting 账号密码（密码登录已被 Turnstile 挡死，仅作回落）
SESSION_TOKEN = os.environ.get("SESSION_TOKEN") or ""   # 手动登录后从浏览器导出的会话 Cookie 值（路径 B）
TG_CHAT_ID    = os.environ.get("TG_CHAT_ID") or ""      # TG chat id,不填写不通知，需和bot token一起填写生效
TG_BOT_TOKEN  = os.environ.get("TG_BOT_TOKEN") or ""    # TG bot token 

# 登录前提校验。
# 2026-12-24：密码登录在 GitHub Actions 的 CI 浏览器里被 Cloudflare Turnstile 卡死
# （预热、render、execute 全试过，token 永为 0，提交即 error=disconnect）。
# 现实可行的是「路径 B」：普通浏览器手动登录后导出会话 Cookie，注入后直接进账单页。
# 故改为：优先 SESSION_TOKEN（Cookie 注入），没有才用 EMAIL + PASSWORD 回落。
if not (SESSION_TOKEN or (EMAIL and PASSWORD)):
    print("❌ 未配置 SESSION_TOKEN，也没有 EMAIL+PASSWORD，无法登录，脚本终止。")
    print("   推荐：手动登录 bot-hosting 后导出会话 Cookie，填到 SESSION_TOKEN。")
    print("   回落：EMAIL + PASSWORD（密码登录可能被 Turnstile 拦截）。")
    sys.exit(1)

# 记录本次登录方式（用于通知）
_LOGIN_METHOD = "Cookie" if SESSION_TOKEN else "Password"

# 站点基础配置
BASE_URL = "https://bot-hosting.net"

# 2026-12-28：按出口 IP 推断的时区（main 里 detect_ip_timezone 后更新）
_IP_TZ = "UTC"

# 账单页路径：站点在 2026-11-12 前后把 /a/billings 迁到 /dash/billings
# （上游同日的提交「页面调整，及时同步」同步改了这一行）。
# 迁移期常见新旧并存，故两个都试、谁通算谁 —— 只硬编码一个，下次再改版又要瞎一次。
BILLINGS_PATHS = ("/dash/billings", "/a/billings")

# 发送tg通知
def send_telegram_message(message: str):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print("⚠️ Telegram 未配置，跳过通知")
        return
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    try:
        requests.post(url, json={"chat_id": TG_CHAT_ID, "text": message}, timeout=10)
        print("✅ Telegram 通知已发送")
    except Exception as e:
        print(f"❌ Telegram 发送失败: {e}")

# 通知格式
def format_notification(status: str, extra: str = "", error: str = "", expiry_date: str = "") -> str:
    local_time = time.gmtime(time.time() + 8 * 3600)
    now = time.strftime("%Y-%m-%d %H:%M:%S", local_time)
    if '@' in EMAIL:
        name, domain = EMAIL.split('@', 1)
        if len(name) > 4:
            masked_email = f"{name[:2]}****{name[-2:]}@{domain}"
        else:
            masked_email = f"{name}@{domain}"
    else:
        masked_email = EMAIL[:2] + '****' 
    
    lines = [
        "🇫🇮 Bot-hosting 续期通知",
        "",
        f"{status}",
        f"👤 登录账户: {masked_email}",
    ]
    lines.append(f"🔐 登录方式: {_LOGIN_METHOD}")
    if expiry_date:
        lines.append(f"📅 到期时间: {expiry_date}")
    if extra:
        lines.append(extra)
    if error:
        lines.append(f"⚠️ 错误信息: {error}")
    lines.append(f"⏱️ 登录时间: {now}")
    return "\n".join(lines)

# ── Turnstile 真实状态判定（2026-11-13 修复）──
# 旧写法只看页面里有没有 "verify you are human" 字样，但挑战界面在 iframe 内部，
# get_page_source() 读不到，于是无论过没过都判定「已通过」—— 带着空 token 提交，
# 服务端回 error=disconnect。这就是 11-13 登录失败的真正原因，该函数已删除。
# 注意：token 只能当参考信号，不能当门槛 —— 2026-11-13 16:52 实测，
# 本站即便一句 token 都读不到，登录照样成功。硬卡 token 反而把流程卡死。
TURNSTILE_TOKEN_JS = r"""
try {
    // 1) 显式 render 出来的 widget（wid 存于 window.__bh_ts_wid）的 token 优先
    if (window.__bh_ts_token) return window.__bh_ts_token;
    if (window.turnstile && window.turnstile.getResponse && window.__bh_ts_wid) {
        var tw = window.turnstile.getResponse(window.__bh_ts_wid);
        if (tw) return tw;
    }
    // 2) 全局默认 widget（无参）
    if (window.turnstile && window.turnstile.getResponse) {
        var t = window.turnstile.getResponse(); if (t) return t;
    }
} catch (e) {}
var el = document.querySelector('input[name="cf-turnstile-response"]');
return el ? (el.value || '') : '';
"""


def js_eval(sb, js_body: str):
    """兼容两种执行模式的 JS 执行器（2026-12-29）。

    背景：`sb.execute_script(js)` 在 WebDriver 模式下把 js 当「函数体」
    （可以写 `return xxx`）；但在 CDP 模式下脚本在全局作用域执行（`return` 非法，
    会报 `SyntaxError: Illegal return statement`）。
    弹窗流程里调过 `sb.cdp.solve_captcha()` / `sb.cdp.click_captcha()` 之后，
    后面再 `sb.execute_script(...)` 就可能走 CDP 路径 → 报 Illegal return statement。
    这里：先试 execute_script（WebDriver 函数体形式），失败则退回
    sb.cdp.evaluate 的表达式形式（用 IIFE 包起来）。
    """
    try:
        return sb.execute_script(js_body)
    except Exception as e:
        msg = str(e)
        is_illegal_return = ("Illegal return" in msg) or ("return" in msg and "SyntaxError" in msg)
        if is_illegal_return and hasattr(sb, "cdp") and hasattr(sb.cdp, "evaluate"):
            try:
                return sb.cdp.evaluate("(function(){" + js_body + "})()")
            except Exception:
                pass
        return None


def turnstile_token(sb) -> str:
    """读当前页面的 Turnstile token，空串表示尚未通过。"""
    try:
        tok = sb.execute_script(TURNSTILE_TOKEN_JS)
        return tok if isinstance(tok, str) else ""
    except Exception:
        return ""


def wait_turnstile_token(sb, timeout=10) -> str:
    """轮询等待 token 就绪，返回 token；超时返回空串。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        tok = turnstile_token(sb)
        if tok:
            return tok
        sb.sleep(1)
    return ""


def sync_turnstile_token_to_page(sb, tok: str) -> bool:
    """把已获得的 Turnstile token 同步到站点表单的隐藏 input。

    正常由站点自己的 widget 生成的 token 通常已经在 input 中；这里再写一次并
    触发 input/change，兼容只更新 widget 内部状态、尚未同步表单字段的情况。
    """
    if not tok:
        return False
    try:
        wrote = sb.execute_script(r"""
            var el = document.querySelector('input[name="cf-turnstile-response"]');
            var ok = false;
            if (el) {
                el.value = arguments[0];
                try {
                    el.dispatchEvent(new Event('input', {bubbles: true}));
                    el.dispatchEvent(new Event('change', {bubbles: true}));
                } catch (e) {}
                ok = true;
            }
            return ok;
        """, tok)
        if wrote:
            print(f"📋 已把 Turnstile token 回填进页面 input（长度 {len(tok)}）")
        return bool(wrote)
    except Exception as e:
        print(f"⚠️ 回填 token 失败: {e}")
        return False


def collect_fingerprint(sb) -> dict:
    """2026-12-24 B 方向：采集浏览器指纹诊断，确认伪装是否生效。"""
    try:
        return sb.execute_script(r"""
            var out = {};
            try { out.ua = navigator.userAgent; } catch (e) {}
            try { out.platform = navigator.platform; } catch (e) {}
            try { out.languages = (navigator.languages || []).join(','); } catch (e) {}
            try { out.language = navigator.language; } catch (e) {}
            try { out.timezone = Intl.DateTimeFormat().resolvedOptions().timeZone; } catch (e) {}
            try { out.hardwareConcurrency = navigator.hardwareConcurrency; } catch (e) {}
            try { out.deviceMemory = navigator.deviceMemory; } catch (e) {}
            try { out.webdriver = navigator.webdriver === true; } catch (e) {}
            try { out.screen = screen.width + 'x' + screen.height; } catch (e) {}
            try { out.viewport = innerWidth + 'x' + innerHeight; } catch (e) {}
            try { out.plugins = navigator.plugins ? navigator.plugins.length : -1; } catch (e) {}
            try { out.touch = (navigator.maxTouchPoints || 0); } catch (e) {}
            try {
                var c = document.createElement('canvas');
                var gl = c.getContext('webgl') || c.getContext('experimental-webgl');
                out.hasWebgl = !!gl;
                if (gl) {
                    var dbg = gl.getExtension('WEBGL_debug_renderer_info');
                    if (dbg) {
                        out.webglVendor = gl.getParameter(dbg.UNMASKED_VENDOR_WEBGL);
                        out.webglRenderer = gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL);
                    }
                }
            } catch (e) {}
            return out;
        """) or {}
    except Exception:
        return {}


def turnstile_page_state(sb) -> dict:
    """区分「页面有验证容器」与「Cloudflare iframe 真的已创建」。"""
    try:
        state = sb.execute_script(r"""
            var frames = document.querySelectorAll(
                'iframe[src*="challenges.cloudflare.com"], '
                + 'iframe[title*="Cloudflare"], iframe[src*="turnstile"]'
            );
            var marker = document.querySelector(
                'input[name="cf-turnstile-response"], .cf-turnstile, [id*="cf-chl-widget"]'
            );
            return {
                hasWidget: !!marker,
                frameCount: frames.length,
                anyFrameCount: document.querySelectorAll('iframe').length,
                webdriver: navigator.webdriver === true,
                readyState: document.readyState,
                // 诊断：所有 iframe 的 src 前 80 字 —— 帮判断 render 出的 widget 到底有没有 iframe
                allIframes: (function() {
                    var a = [];
                    var f = document.querySelectorAll('iframe');
                    for (var i = 0; i < f.length && i < 16; i++) {
                        a.push((f[i].src || '(no src)').slice(0, 80));
                    }
                    return a;
                })(),
                // 诊断：render 出的 widget 容器里有没有 iframe
                renderedBox: (function() {
                    var b = document.getElementById('bh-renew-ts-box')
                        || document.querySelector('[id*="cf-chl"]');
                    if (!b) return null;
                    return {
                        hasIframe: !!b.querySelector('iframe'),
                        kids: b.children.length,
                        html: (b.innerHTML || '').slice(0, 200)
                    };
                })()
            };
        """)
        return state if isinstance(state, dict) else {}
    except Exception:
        return {}


def log_turnstile_failure(sb, state: dict) -> None:
    """控件未创建时留下一次有用的现场，不再重复打印相同点击日志。"""
    print(f"🧪 Turnstile 最终状态: {state}")
    try:
        resources = sb.execute_script(r"""
            var out = [];
            var entries = performance.getEntriesByType('resource') || [];
            for (var i = 0; i < entries.length; i++) {
                if ((entries[i].name || '').indexOf('challenges.cloudflare') >= 0) {
                    out.push(entries[i].name.slice(0, 100) + ' '
                             + Math.round(entries[i].duration) + 'ms');
                }
            }
            return out.slice(0, 8);
        """)
        print(f"🧪 Cloudflare 资源: {resources}")
    except Exception as e:
        print(f"⚠️ 资源诊断失败: {e}")
    try:
        logs = sb.driver.get_log('browser')
        errors = [x for x in logs if x.get('level') in ('SEVERE', 'WARNING')]
        for item in errors[-4:]:
            print(f"🧪 console [{item.get('level')}] {item.get('message', '')[:400]}")
    except Exception:
        pass
    try:
        sb.save_screenshot("login_turnstile_failed.png")
        print("📸 已保存登录验证现场: login_turnstile_failed.png")
    except Exception:
        pass


# ── Turnstile 坐标点击（2026-12-16 借上游方案）──
# 实测：sb.uc_gui_click_captcha() 在「续期弹窗」里点不中 ——
#   #109 跑满 90 秒等待，续期按钮始终 disabled，最后失败。
# 上游 eooce 的成功做法是：找出 challenges.cloudflare.com 的 iframe，
#   按它的 getBoundingClientRect() 算坐标，换算成屏幕绝对坐标，
#   再用 xdotool 发「真实鼠标移动+点击」——对 Shadow DOM / iframe 都有效。
# 本机 renew.yml 的依赖里已经有 xdotool，直接可用。
TS_COORDS_JS = """
function findWidget(root) {
    // 2026-12-23 放宽匹配：只要 src 含 cloudflare / turnstile / challenge 都算，
    // 原来只认 challenges.cloudflare.com，新版 iframe 可能换了域名或路径。
    var els = root.querySelectorAll(
        'iframe[src*="cloudflare"], iframe[src*="turnstile"], iframe[src*="challenge"], '
        + '.cf-turnstile, [id*="cf-chl"]');
    for (var i = 0; i < els.length; i++) {
        var r = els[i].getBoundingClientRect();
        if (r.width > 50 && r.height > 20) return els[i];
    }
    var all = root.querySelectorAll('*');
    for (var j = 0; j < all.length; j++) {
        if (all[j].shadowRoot) {
            var f = findWidget(all[j].shadowRoot);
            if (f) return f;
        }
    }
    return null;
}
function boxFromTokenInput() {
    var el = document.querySelector('input[name="cf-turnstile-response"]');
    var cur = el ? el.parentElement : null;
    for (var k = 0; k < 6 && cur; k++) {
        var r = cur.getBoundingClientRect();
        if (r.width > 100 && r.width < 600 && r.height > 30 && r.height < 140) return cur;
        cur = cur.parentElement;
    }
    return null;
}
// 在容器内部找真正可点的东西：iframe（哪怕 src 不匹配）、button、[role=checkbox] 等
function findClickableInside(box) {
    var sel = 'iframe, button, [role="checkbox"], input[type="checkbox"], a[href]';
    var els = box.querySelectorAll(sel);
    for (var i = 0; i < els.length; i++) {
        var r = els[i].getBoundingClientRect();
        if (r.width > 10 && r.height > 10) return els[i];
    }
    return null;
}
var hit = findWidget(document) || boxFromTokenInput();
var out = null;
if (hit) {
    // 若 hit 只是个大容器（div），看看里面有没有更精确的可点元素
    var tag = hit.tagName ? hit.tagName.toLowerCase() : '?';
    var sub = null;
    if (tag !== 'iframe') {
        try { sub = findClickableInside(hit); } catch (e) {}
    }
    var target = sub || hit;
    var hr = target.getBoundingClientRect();
    out = {
        cx: Math.round(hr.x + 30),
        cy: Math.round(hr.y + hr.height / 2),
        tag: target.tagName ? target.tagName.toLowerCase() : '?',
        w: Math.round(hr.width),
        h: Math.round(hr.height),
        // 诊断：命中链 —— 先找到什么、再缩到哪个子元素
        hitTag: tag,
        hitW: Math.round(hit.getBoundingClientRect().width),
        hitH: Math.round(hit.getBoundingClientRect().height),
        foundSub: !!sub,
        // 该容器内所有可见子元素的简明清单（帮忙判断里面有什么）
        kids: (function() {
            var a = [];
            var els = hit.querySelectorAll('*');
            for (var i = 0; i < els.length && i < 8; i++) {
                var e = els[i];
                var rr = e.getBoundingClientRect();
                if (rr.width > 5 && rr.height > 5) {
                    a.push(e.tagName.toLowerCase() + ':' + Math.round(rr.width) + 'x' + Math.round(rr.height));
                }
            }
            return a;
        })(),
        vw: window.innerWidth,
        vh: window.innerHeight,
        sy: window.scrollY || 0,
        // 全页 iframe 清单（src 前 60 字 + 尺寸）—— 若全是空的说明 Turnstile 没渲染 iframe
        iframes: (function() {
            var a = [];
            var f = document.querySelectorAll('iframe');
            for (var i = 0; i < f.length && i < 12; i++) {
                var rr = f[i].getBoundingClientRect();
                a.push((f[i].src || '(no src)').slice(0, 60) + ' '
                       + Math.round(rr.width) + 'x' + Math.round(rr.height));
            }
            return a;
        })(),
        // 诊断：显式 render 出来的容器里有什么（hasIframe / kids / 前 120 字 html）
        renderedBox: (function() {
            var b = document.getElementById('bh-renew-ts-box')
                || document.querySelector('[id*="cf-chl"]');
            if (!b) return null;
            return {
                hasIframe: !!b.querySelector('iframe'),
                kids: b.children.length,
                html: (b.innerHTML || '').slice(0, 120)
            };
        })(),
        // 页面里有没有 window.turnstile 对象（Turnstile JS 是否加载了）
        hasTurnstileJs: !!(window.turnstile && window.turnstile.getResponse),
        // 诊断：页面里有无 turnstile 的 script 标签
        tsScript: (function() {
            var s = document.querySelectorAll('script[src*="turnstile"], script[src*="challenges.cloudflare"]');
            return s.length;
        })(),
        // 诊断：cf-turnstile-response input 是否存在
        hasRespInput: !!document.querySelector('input[name="cf-turnstile-response"]')
    };
}
return out;
"""


def _turnstile_click_coords(sb, locate_timeout=10):
    """拿到 Turnstile 控件的相对坐标 (cx, cy)；找不到返回 None。"""
    deadline = time.time() + locate_timeout
    while time.time() < deadline:
        try:
            c = sb.execute_script(TS_COORDS_JS)
            if c and isinstance(c, dict) and "cx" in c and "cy" in c:
                return c
        except Exception:
            pass
        time.sleep(1)
    return None


def is_ad_vignette(sb) -> bool:
    """2026-12-29：检测是否盖着 Google 广告弹窗（全屏 iframe）。

    实测（12-29 日志）：点外部续期按钮后冒出 `googleads...zrt_lookup_f` iframe，
    尺寸 1919x992 / 1005x297 盖住全屏 → xdotool 点 Turnstile 的坐标点到了广告上，
    结果页面被带到「游戏列表」页（可见按钮变成 '展开全部 191 款游戏'）。
    判据：非 Cloudflare 的 iframe 盖住视口中心 / 占视口一半以上 → 认定为广告弹窗。
    """
    try:
        return bool(sb.execute_script(r"""
            var vw = window.innerWidth, vh = window.innerHeight;
            var ifr = document.querySelectorAll('iframe');
            for (var i = 0; i < ifr.length; i++) {
                var s = (ifr[i].src || '') + '|' + (ifr[i].id || '');
                if (s.indexOf('challenges.cloudflare.com') >= 0) continue;
                var r = ifr[i].getBoundingClientRect();
                var coversCenter = r.left <= vw / 2 && r.right >= vw / 2
                    && r.top <= vh / 2 && r.bottom >= vh / 2;
                if (coversCenter || (r.width >= vw / 2 && r.height >= vh / 2)) return true;
            }
            return document.querySelector('#dismiss-button, #dismiss-button-element, .continue-prompt-text') !== null;
        """))
    except Exception:
        return False


def close_ad_vignette(sb) -> bool:
    """2026-12-29：关闭 Google 广告弹窗（Close 按钮在跨域广告 iframe 里）。

    关闭按钮在广告 iframe 内部：`div#dismiss-button[role=button][aria-label="Close ad"]`
    > `div#dismiss-button-element > div.continue-prompt-text "Close"`。
    顶层 document 查不到，必须切进 iframe 再点。点失败就把广告节点当点击目标直接点。
    """
    try:
        # 方式1：顶层 document 里如果有广告 Close 节点直接点
        hit = sb.execute_script(r"""
            var el = document.querySelector('#dismiss-button, #dismiss-button-element, .continue-prompt-text');
            if (el) { el.click(); return 'TOP'; }
            return '';
        """)
        if hit:
            print(f"🖼️ 已点击顶层广告 Close: {hit}")
            return True
        # UC 模式下 sb.driver 可能处于断开状态（seleniumbase 走 CDP），先确保连接
        try:
            d = sb.driver
            if hasattr(d, "is_connected") and not d.is_connected():
                d.connect()
        except Exception:
            pass
        # 方式2：切进广告 iframe，点最内层的 Close 文字（事件冒泡到 #dismiss-button）
        try:
            frames = sb.driver.find_elements("css selector", "iframe")
        except Exception:
            frames = []
        for f in frames:
            try:
                fr = sb.driver.execute_script(
                    "var r = arguments[0].getBoundingClientRect();"
                    " return [r.left, r.top, r.width, r.height];", f)
                if not fr or fr[2] < 200 or fr[3] < 100:
                    continue   # 太小的不是广告弹窗
                sb.driver.switch_to.frame(f)
            except Exception:
                continue
            try:
                for sel in ('.continue-prompt-text', '#dismiss-button-element', '#dismiss-button'):
                    try:
                        if sb.driver.find_elements("css selector", sel):
                            el = sb.driver.find_element("css selector", sel)
                            try:
                                el.click()
                            except Exception:
                                sb.execute_script("arguments[0].click();", el)
                            print(f"🖼️ 已切进广告 iframe 并点击 Close ({sel})")
                            sb.driver.switch_to.default_content()
                            return True
                    except Exception:
                        continue
            finally:
                try:
                    sb.driver.switch_to.default_content()
                except Exception:
                    pass
        return False
    except Exception as e:
        print(f"⚠️ 关闭广告弹窗出错: {e}")
        try:
            sb.driver.switch_to.default_content()
        except Exception:
            pass
        return False


def ensure_no_ad(sb, renew_selector=None) -> bool:
    """2026-12-29：确保广告弹窗没盖住页面（没有就跳过，有就关掉）。

    关不掉时（传了 renew_selector）刷新页面并重新点续期按钮，最多 3 轮。
    """
    for _ in range(3):
        if not is_ad_vignette(sb):
            return True
        print("🖼️ 检测到广告弹窗，尝试点击 Close 关闭...")
        try:
            sb.save_screenshot("ad_vignette.png")
            print("📸 已保存广告弹窗截图: ad_vignette.png")
        except Exception:
            pass
        if close_ad_vignette(sb):
            sb.sleep(2)
            continue
        print("⚠️ 广告弹窗关不掉")
        if not renew_selector:
            return False
        try:
            sb.refresh()
            sb.wait_for_ready_state_complete()
            sb.sleep(3)
            sb.click(renew_selector)
            sb.sleep(6)
        except Exception as e:
            print(f"⚠️ 刷新后重新点击续期按钮失败: {e}")
    return not is_ad_vignette(sb)


def click_turnstile_by_xdotool(sb) -> bool:
    """用 xdotool 发真实鼠标点击 Turnstile 控件的复选框（上游 eooce 同款）。"""
    c = _turnstile_click_coords(sb, locate_timeout=10)
    if not c:
        print("⚠️ 未找到 Turnstile 控件（iframe/ .cf-turnstile）")
        return False

    try:
        # 相对坐标 → 屏幕绝对坐标。浏览器窗口在虚拟屏上的位置由 screenX/screenY 给出；
        # outerHeight - innerHeight 是浏览器自身的工具栏高度，需要补上。
        wi = sb.execute_script(
            "return '' + (window.screenX || 0) + '|' + (window.screenY || 0) + '|' +"
            " window.outerHeight + '|' + window.innerHeight;"
        )
        parts = str(wi).split("|")
        sx, sy = int(parts[0] or 0), int(parts[1] or 0)
        # 修复潜在坑：window.outerHeight 为 0 时，字符串 "0" 是「真值」，
        # `parts[2] or 800` 拿不到默认值 → bar 可能变成 -753（坐标全废）。
        # 这里先判 0 再兜底。
        oh = int(parts[2]) if parts[2].strip().lstrip("-").isdigit() else 0
        ih = int(parts[3]) if parts[3].strip().lstrip("-").isdigit() else 768
        bar = (oh - ih) if oh > 0 else 0
        ax = int(c["cx"]) + sx
        ay = int(c["cy"]) + sy + bar

        print(f"🖱️ 用 xdotool 点击 Turnstile ({ax}, {ay}) "
              f"[目标 <{c.get('tag','?')}> {c.get('w','?')}x{c.get('h','?')} "
              f"viewport {c.get('vw','?')}x{c.get('vh','?')} scrollY={c.get('sy',0)}]")
        # 诊断：命中链（外层容器是什么、内部子元素清单）
        if c.get('hitTag'):
            print(f"   ↳ 容器 <{c['hitTag']}> {c.get('hitW','?')}x{c.get('hitH','?')} "
                  f"内部缩到 <{c.get('tag')}>? foundSub={c.get('foundSub')} "
                  f"子元素: {c.get('kids')}")
        # 全页 iframe 清单 + Turnstile JS 是否加载
        print(f"   ↳ 全页 iframe: {c.get('iframes')} | window.turnstile 存在: {c.get('hasTurnstileJs')}")
        # 诊断：页面上有没有 Turnstile 的 script 标签、有没有 response input
        if c.get('tsScript') or c.get('hasRespInput') is not None:
            print(f"   ↳ turnstile script: {c.get('tsScript')} | "
                  f"cf-turnstile-response input 存在: {c.get('hasRespInput')}")
        # 先激活 Chrome 窗口：不激活的话，鼠标事件可能落到别的窗口上
        # （xvfb 里通常只有一个窗口，但保险起见照上游做法执行）
        activated = False
        for cls in ("chrome", "chromium", "Chromium", "google-chrome", "Google-chrome"):
            try:
                r = subprocess.run(
                    ["xdotool", "search", "--onlyvisible", "--class", cls],
                    capture_output=True, text=True, timeout=3)
                wids = [w for w in r.stdout.strip().split("\n") if w.strip()]
                if wids:
                    subprocess.run(["xdotool", "windowactivate", "--sync", wids[0]],
                                   timeout=3, stderr=subprocess.DEVNULL)
                    print(f"🪟 已激活窗口 class={cls} wid={wids[0]}")
                    time.sleep(0.2)
                    activated = True
                    break
            except Exception:
                pass
        if not activated:
            # 后备：激活当前活动窗口（xvfb 下 Chrome 通常已是唯一窗口）
            try:
                subprocess.run(["xdotool", "getactivewindow", "windowactivate"],
                               timeout=3, stderr=subprocess.DEVNULL)
                print("🪟 未按 class 找到窗口，退回 getactivewindow 激活")
            except Exception:
                pass
        for cmd in (
            ["xdotool", "mousemove", "--sync", str(ax), str(ay)],
            ["xdotool", "click", "1"],
        ):
            try:
                subprocess.run(cmd, timeout=3, stderr=subprocess.DEVNULL)
            except Exception:
                pass
        time.sleep(2)
        return True
    except Exception as e:
        print(f"⚠️ xdotool 坐标点击失败: {e}")
        return False


# 获取当前出口ip
def get_current_ip(proxy_server: str = "") -> str:
    proxies = None
    if proxy_server:
        proxies = {"http": proxy_server, "https": proxy_server}
    response = requests.get("https://api.ip.sb/ip", proxies=proxies, timeout=15)
    response.raise_for_status()
    return response.text.strip()


def detect_ip_timezone(ip: str, proxy_server: str = "") -> str:
    """按出口 IP 查时区（2026-12-28：时区要与出口 IP 地理一致，别写死）。

    先查 ipinfo.io，失败再查 ip-api.com（两个免费接口互为备用）。
    2026-12-29 实测：ipinfo 经代理偶尔失败 → 返回了 UTC（与 IP 地理不一致）。
    都失败返回 UTC。
    """
    if not ip:
        return "UTC"
    proxies = {"http": proxy_server, "https": proxy_server} if proxy_server else None
    # 源1：ipinfo.io
    try:
        r = requests.get(f"https://ipinfo.io/{ip}/json", proxies=proxies, timeout=15)
        if r.status_code == 200:
            tz = (r.json() or {}).get("timezone") or ""
            if tz and "/" in tz:
                return tz
        print(f"⚠️ ipinfo 时区查询失败: HTTP {getattr(r, 'status_code', '?')}")
    except Exception as e:
        print(f"⚠️ ipinfo 时区查询异常: {type(e).__name__}: {str(e)[:100]}")
    # 源2：ip-api.com
    try:
        r = requests.get(f"http://ip-api.com/json/{ip}?fields=timezone",
                         proxies=proxies, timeout=15)
        if r.status_code == 200:
            tz = (r.json() or {}).get("timezone") or ""
            if tz and "/" in tz:
                return tz
        print(f"⚠️ ip-api 时区查询失败: HTTP {getattr(r, 'status_code', '?')}")
    except Exception as e:
        print(f"⚠️ ip-api 时区查询异常: {type(e).__name__}: {str(e)[:100]}")
    return "UTC"


def check_turnstile_reachable(proxy_server: str = "") -> None:
    """诊断：代理/本机能否访问 Turnstile 的资源（2026-12-23 起疑）。

    Turnstile 的 iframe 来自 challenges.cloudflare.com。
    若代理线路对这个域名不通，iframe 渲染不出来 → 点了 div 也没反应、
    token 永远读不到。启动时先探一下，日志里留下证据。
    """
    proxies = {"http": proxy_server, "https": proxy_server} if proxy_server else None
    for url in ("https://challenges.cloudflare.com/turnstile/v0/api.js",
                "https://challenges.cloudflare.com/"):
        try:
            r = requests.get(url, proxies=proxies, timeout=12)
            print(f"🌐 可达性探测 {url} → HTTP {r.status_code} ({len(r.content)} 字节)")
        except Exception as e:
            print(f"⚠️ 可达性探测 {url} 失败: {type(e).__name__}: {str(e)[:120]}")

# 时间格式化
def format_countdown(countdown_str: str) -> str:
    try:
        h, m, _ = countdown_str.split(':')
        h = int(h)
        m = int(m)
        if h > 0:
            return f"{h}h{m}min"
        else:
            return f"{m}min"
    except:
        return countdown_str

# 判断是否为「前序刚续期成功」：倒计时落在 23~24 小时区间
# 原理：兜底触发只比主触发晚 20 分钟。若本次跑起来看到倒计时是 23:4x:xx，
#       说明不到 1 小时前已有人成功续期 —— 那就是前序（主触发）已经干成了。
#       此时应静默退出：不推送通知、不重复操作，也不标记失败。
def is_recently_renewed(countdown_str: str, hours_threshold: int = 23) -> bool:
    try:
        h = int(str(countdown_str).split(':')[0])
        return hours_threshold <= h <= 24
    except Exception:
        return False


# ── 日期处理 ──
# 站点 2026-11-12 前后调整了页面，日期写法可能变成 <13 Nov 2026>、<2026-11-13> 等。
# 旧正则只认 \d{2} 的 YYYY/MM/DD 与 MM/DD/YYYY，格式一变就提取不到，
# 进而把「续期成功」误判成「结果未知」。这是继登录方式之后最容易中的暗坑。
_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun",
     "jul", "aug", "sep", "oct", "nov", "dec"), 1)}


def normalize_date(date_str: str) -> str:
    """把各种日期写法统一成 YYYY/MM/DD；不合法返回 None（绝不返回垃圾值）。"""
    s = (date_str or "").strip()
    # 13 Nov 2026 / 13 November 2026
    m = re.match(r"(\d{1,2})\s+([A-Za-z]{3,9})\s+(\d{4})", s)
    if m:
        mon = _MONTHS.get(m.group(2)[:3].lower())
        if mon:
            cand = f"{m.group(3)}/{mon:02d}/{int(m.group(1)):02d}"
            return cand if _is_plausible_date(cand) else None
    # 11/13/2026、2026/11/13、2026-11-13
    parts = re.split(r"[/-]", re.sub(r"\s+", "", s))
    if len(parts) == 3:
        try:
            if len(parts[0]) == 4:          # YYYY/MM/DD
                cand = f"{parts[0]}/{int(parts[1]):02d}/{int(parts[2]):02d}"
                return cand if _is_plausible_date(cand) else None
            if len(parts[2]) == 4:          # MM/DD/YYYY
                cand = f"{parts[2]}/{int(parts[0]):02d}/{int(parts[1]):02d}"
                return cand if _is_plausible_date(cand) else None
        except ValueError:
            pass
    return None


def _is_plausible_date(ymd: str) -> bool:
    """合理性校验：年份必须在 [当前年-1, 当前年+10]，月 1-12，日 1-31。

    2026-12-16 实测事故：页面 HTML 里某个非日期数字串（如 data-v-3925/10/26、
    SVG 坐标等）被 DATE_RE 匹配成 3925/10/26 并上报为到期日，误导判断。
    没有合理性校验时，正则匹配到的任何 `四位/两位/两位` 数字都会被当日期。
    """
    try:
        y, m, d = (int(x) for x in ymd.split("/"))
    except Exception:
        return False
    cur = datetime.now().year
    return (cur - 1 <= y <= cur + 10) and 1 <= m <= 12 and 1 <= d <= 31


# 注意：上游 2026-11-12 那版正则只写了 \d{4}-\d{2}-\d{2}（ISO 横线版），
# 漏掉了 \d{4}/\d{1,2}/\d{1,2}（斜杠版）。而页面与 TG 通知实际用的就是 2026/11/13 这种写法，
# 照搬会直接读不到日期 —— 这里用 [-/] 把两种分隔符一并覆盖。
DATE_RE = (r"(\d{4}[-/]\d{1,2}[-/]\d{1,2}"
           r"|\d{1,2}/\d{1,2}/\d{4}"
           r"|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})")

# 倒计时文案：新版页面可能写成 "Renewal cooldown"，小时也可能只有一位
# 2026-12-24：站点按 IP 切语言，中文界面倒计时可能是「续期倒计时 HH:MM:SS」/「续期 XXX 后」
CD_RE = r"(?:(?:Renew in|Renewal cooldown|续期倒计时|续期剩余|续期)\s*(\d{1,2}:\d{2}:\d{2}))"


def extract_expiry_date(page_source: str) -> str:
    """全文找到期日。命中非法值（如 3925/10/26）时继续找下一个，不返回垃圾。"""
    for pattern in (r"[Ee]xpires\s*[:\-]?\s*" + DATE_RE, DATE_RE):
        for match in re.finditer(pattern, page_source):
            d = normalize_date(match.group(1))
            if d:
                return d
    return None


def get_expiry_from_dom(sb) -> str:
    """优先从 st-meta 元素取到期日 —— 站点用它渲染，比全文正则抗改版。"""
    for selector in ("span.st-meta", ".st-meta", '[class*="st-meta"]'):
        try:
            if sb.is_element_present(selector):
                for match in re.finditer(DATE_RE, sb.get_text(selector)):
                    d = normalize_date(match.group(1))
                    if d:
                        return d
        except Exception:
            pass
    return None


def open_billings(sb) -> str:
    """打开账单页：优先新路径 /dash/billings，失败回落 /a/billings，返回最终 URL。"""
    last_url = ""
    for path in BILLINGS_PATHS:
        try:
            url = BASE_URL + path
            print(f"🌐 访问 {url} ...")
            sb.open(url)
            sb.wait_for_ready_state_complete()
            sb.sleep(3)
            last_url = sb.get_current_url()
            if "billings" in last_url and "/login" not in last_url and "error=" not in last_url:
                return last_url
            print(f"⚠️ {path} 未落到账单页，当前URL: {last_url}")
        except Exception as e:
            print(f"⚠️ 访问 {path} 异常: {e}")
    return last_url


def list_clickable(sb, limit: int = 12):
    """列出页面上可见按钮/链接的文案 —— 诊断「点的到底是不是目标元素」用。"""
    try:
        return sb.execute_script(
            r"""const els = [...document.querySelectorAll('button,a[role=button]')];
                 return els.filter(x => x.getBoundingClientRect().width > 0)
                           .map(x => (x.innerText || '').trim().replace(/\s+/g, ' '))
                           .filter(t => t).slice(0, %d);""" % limit
        )
    except Exception:
        return []

# ── 关闭「广告拦截器」提示弹窗 ──
# 2026-12-23 主公实测：进入 /dash/billings 后站点会弹一个 modal：
#   「广告让免费套餐保持免费 —— 你的广告拦截器隐藏了它们 ...」
#   两个按钮：[查看套餐]（蓝色主按钮）和 [继续使用免费套餐]（次要）。
# 这个 modal 有遮罩，不关掉它，后面的续期按钮 / 倒计时全被挡住。
# 注意：按钮文案是中文（站点按浏览器语言显示），也可能是英文
#   "Continue with free plan" / "Continue using the free plan"。
# 点中「继续使用免费套餐」即可，绝不能点「查看套餐」（会进购买页）。
def dismiss_adblock_modal(sb) -> bool:
    dismissed = False
    for attempt in range(1, 3):
        try:
            # 找按钮：先按文案（中英文），都找不到再走结构兜底
            btn = None
            for sel in (
                'button:contains("继续使用免费套餐")',
                'button:contains("Continue with the free plan")',
                'button:contains("Continue with free plan")',
                'button:contains("继续使用")',
                'button:contains("Keep using the free plan")',
            ):
                if sb.is_element_present(sel):
                    btn = sel
                    break

            # 结构兜底：弹窗里除「查看套餐 / View plans」之外的那个按钮
            # （截图里是 [查看套餐] 为主按钮 + [继续使用免费套餐] 为次要按钮）
            if not btn:
                try:
                    pick = sb.execute_script(r"""
                        var out = '';
                        var dlg = document.querySelector('[role="dialog"], div.fixed, div.inset-0');
                        if (dlg) {
                            var btns = dlg.querySelectorAll('button, a[role="button"], a');
                            var avoid = /查看套餐|view plans?|upgrade|billing|pricing/i;
                            for (var i = 0; i < btns.length; i++) {
                                var t = (btns[i].innerText || '').trim();
                                var r = btns[i].getBoundingClientRect();
                                if (r.width > 40 && r.height > 15 && t && !avoid.test(t)) {
                                    out = t; break;
                                }
                            }
                        }
                        return out;
                    """)
                    if pick:
                        print(f"🪟 兜底找到弹窗按钮: {pick!r}")
                        btn = f'button:contains("{pick}")'
                except Exception:
                    pass

            if not btn:
                # 找不到按钮 → 弹窗可能根本不存在（或已关）
                break
            sb.click(btn, timeout=5)
            print(f"🪟 关闭广告拦截提示弹窗：{btn}")
            sb.sleep(2)
            dismissed = True
        except Exception as e:
            print(f"⚠️ 第 {attempt} 次关弹窗失败: {e}")
            break
    if dismissed:
        sb.sleep(1)
    return dismissed


def cdp_turnstile_state(sb) -> dict:
    """在 CDP 模式下读取真实 iframe 与隐藏 input 状态。"""
    try:
        if not (hasattr(sb, "cdp") and hasattr(sb.cdp, "evaluate")):
            return {}
        state = sb.cdp.evaluate(r"""(() => {
            const frames = document.querySelectorAll(
                'iframe[src*="challenges.cloudflare.com"], '
                + 'iframe[title*="Cloudflare"], iframe[src*="turnstile"]'
            );
            const marker = document.querySelector(
                'input[name="cf-turnstile-response"], .cf-turnstile, [id*="cf-chl-widget"]'
            );
            const response = document.querySelector('input[name="cf-turnstile-response"]');
            const widget = document.querySelector('.cf-turnstile, [data-sitekey]');
            return {
                hasWidget: !!marker,
                frameCount: frames.length,
                anyFrameCount: document.querySelectorAll('iframe').length,
                tokenLen: response ? (response.value || '').length : 0,
                webdriver: navigator.webdriver === true,
                readyState: document.readyState,
                cookieCount: document.cookie ? document.cookie.split(';').length : 0,
                sitekey: widget ? (widget.getAttribute('data-sitekey') || null) : null,
                appearance: widget ? (widget.getAttribute('data-appearance') || null) : null,
                execution: widget ? (widget.getAttribute('data-execution') || null) : null,
                srcSitekey: (document.documentElement.outerHTML.match(/0x4AAAAAAA[0-9A-Za-z_-]+/) || [null])[0],
                tsApi: window.turnstile ? Object.keys(window.turnstile).join(',') : null
            };
        })()""")
        return state if isinstance(state, dict) else {}
    except Exception as e:
        print(f"⚠️ CDP 验证状态读取失败: {e}")
        return {}


def cdp_execute_turnstile(sb) -> str:
    """触发站点已有 Turnstile widget 的 execute 模式，不新建 widget。"""
    try:
        if not (hasattr(sb, "cdp") and hasattr(sb.cdp, "evaluate")):
            return "NO_CDP"
        result = sb.cdp.evaluate(r"""(() => {
            try {
                if (!window.turnstile || typeof window.turnstile.execute !== 'function') {
                    return 'NO_EXECUTE';
                }
                const input = document.querySelector('input[name="cf-turnstile-response"]');
                const widgetId = (input && input.id && input.id.endsWith('_response'))
                    ? input.id.slice(0, -'_response'.length) : null;
                const container = document.querySelector('.cf-turnstile, [data-sitekey]')
                    || (input ? input.parentElement : null);
                if (widgetId) {
                    try {
                        window.turnstile.execute(widgetId);
                        return 'EXECUTED_ID';
                    } catch (e1) {}
                }
                if (container) {
                    try {
                        window.turnstile.execute(container);
                        return 'EXECUTED_CONTAINER';
                    } catch (e2) {}
                }
                window.turnstile.execute();
                return 'EXECUTED_DEFAULT';
            } catch (e) {
                return 'ERR:' + String((e && e.message) || e).slice(0, 120);
            }
        })()""")
        return str(result)
    except Exception as e:
        return f"ERR:{e}"


def cdp_render_turnstile(sb) -> str:
    """用站点注入的 sitekey 显式 render 一个真实 Turnstile widget。

    站点是 SvelteKit + JS 显式渲染，DOM 里没有 data-sitekey 属性，
    但页面 HTML 的 env 里有 PUBLIC_TURNSTILE_SITE_KEY。
    之前 execute(widgetId) 是对不存在的 widgetId 空转（不报错但不生效），
    这里改为真正调用 turnstile.render() 把 widget 挂到可见容器上，
    appearance 强制 always + execution 强制 onrender，逼 Cloudflare 真正签发 token。
    """
    try:
        if not (hasattr(sb, "cdp") and hasattr(sb.cdp, "evaluate")):
            return "NO_CDP"
        result = sb.cdp.evaluate(r"""(() => {
            try {
                if (!window.turnstile || typeof window.turnstile.render !== 'function') {
                    return 'NO_RENDER_API';
                }
                // 1) 找站点自己的 sitekey：优先全局 env 变量，其次 DOM 属性
                let sitekey = null;
                try {
                    const env = window.__SVELTEKIT__ || window.__sveltekit_env__
                        || window.PUBLIC_TURNSTILE_SITE_KEY || null;
                    if (env && env.PUBLIC_TURNSTILE_SITE_KEY) sitekey = env.PUBLIC_TURNSTILE_SITE_KEY;
                } catch (e0) {}
                if (!sitekey) {
                    const el = document.querySelector('[data-sitekey]');
                    if (el) sitekey = el.getAttribute('data-sitekey');
                }
                if (!sitekey) {
                    // 从脚本/HTML 文本里抓 0x4AAAAAA... 形式的 sitekey
                    const m = String(document.documentElement.outerHTML).match(/0x4AAAAAAA[0-9A-Za-z_-]+/);
                    if (m) sitekey = m[0];
                }
                if (!sitekey) return 'NO_SITEKEY';

                // 2) 如果已有 render 出来的隐藏 token 字段，把它挂到可见容器
                const old = document.querySelector('.cf-turnstile, [data-sitekey]');
                if (old) {
                    const f = old.querySelector('iframe');
                    const i = old.querySelector('input[name="cf-turnstile-response"]');
                    if (f || (i && i.value)) return 'ALREADY_RENDERED';
                }

                // 3) 建一个真实可见容器（放在 body 或 form 附近）
                let box = document.getElementById('bh-ts-box');
                if (!box) {
                    box = document.createElement('div');
                    box.id = 'bh-ts-box';
                    box.className = 'cf-turnstile';
                    box.style.cssText = 'position:fixed;left:20px;bottom:20px;z-index:2147483000;';
                    (document.body || document.documentElement).appendChild(box);
                }
                // 清掉上次 render 的残留
                box.innerHTML = '';

                let wid = null;
                try {
                    wid = window.turnstile.render(box, {
                        sitekey: sitekey,
                        appearance: 'always',
                        execution: 'render',
                        callback: function(tok) {
                            try {
                                window.__bh_ts_token = tok;
                                const inp = document.querySelector('input[name="cf-turnstile-response"]');
                                if (inp) { inp.value = tok; inp.dispatchEvent(new Event('input', {bubbles:true})); }
                            } catch (ee) {}
                        },
                        'error-callback': function(err) {
                            window.__bh_ts_err = String(err);
                        }
                    });
                } catch (er) {
                    return 'RENDER_THROW:' + String((er && er.message) || er).slice(0, 120);
                }
                window.__bh_ts_wid = wid;
                return 'RENDERED:' + wid + ' sitekey=' + sitekey;
            } catch (e) {
                return 'ERR:' + String((e && e.message) || e).slice(0, 120);
            }
        })()""")
        return str(result)
    except Exception as e:
        return f"ERR:{e}"


def login_via_cookie(sb) -> tuple[bool, str, str, str]:
    """路径 B：注入手动登录后导出的会话 Cookie，跳过登录表单直接进账单页。

    SESSION_TOKEN 值来自普通浏览器：F12 → Application → Cookies → bot-hosting.net
    → 找会话 Cookie（上游老版本用的是 session_token）。值是敏感凭据，放 GitHub Secret。
    返回：(login_ok, current_url, current_title, login_error)
    """
    current_url, current_title = "", ""
    try:
        print("🍪 路径 B：用 SESSION_TOKEN 注入 Cookie 跳过登录表单")
        print("🌐 先打开首页建立域名上下文")
        sb.open("https://bot-hosting.net/")
        sb.wait_for_ready_state_complete()
        sb.sleep(2)

        # 注入会话 Cookie（上游老版本用的名字就是 session_token）
        try:
            sb.add_cookie({
                "name": "session_token",
                "value": SESSION_TOKEN,
                "domain": "bot-hosting.net",
                "path": "/",
            })
            print("🍪 已注入 Cookie: session_token")
        except Exception as e:
            print(f"⚠️ 注入 session_token 失败: {e}")

        # 直接访问账单页确认登录态
        for path in BILLINGS_PATHS:
            print(f"🌐 访问 {BASE_URL}{path} ...")
            sb.open(BASE_URL + path)
            sb.wait_for_ready_state_complete()
            sb.sleep(3)
            current_url = sb.get_current_url()
            current_title = sb.get_page_title()
            print(f"📝 当前URL: {current_url}, Title: {current_title}")
            if "billings" in current_url and "/login" not in current_url and "error=" not in current_url:
                print("✅ Cookie 登录成功，已进入账单页")
                return True, current_url, current_title, ""

        # 没进账单页：记录失败快照
        try:
            sb.save_screenshot("login_cookie_result.png")
            print("📸 已保存 Cookie 登录结果截图: login_cookie_result.png")
        except Exception:
            pass
        error = "Cookie 注入后仍未到达账单页（SESSION_TOKEN 可能已过期或名字不对）"
        m_err = re.search(r"[?&]error=([^&]+)", current_url)
        if m_err:
            error = f"Cookie 注入后返回 error={m_err.group(1)}"
        return False, current_url, current_title, error
    except Exception as e:
        login_error = f"{type(e).__name__}: {str(e)[:180]}"
        try:
            current_url = sb.get_current_url()
            current_title = sb.get_page_title()
        except Exception:
            pass
        print(f"❌ Cookie 登录异常: {login_error}")
        return False, current_url, current_title, login_error


def render_turnstile_in_modal(sb) -> str:
    """在续期弹窗里显式 render 一个 Turnstile widget（弹窗容器是空 div 时的补救）。

    与登录页同一类问题：弹窗里的 [id*="cf-chl"] 容器是 356x71 的空 div，里面
    没有 iframe（全页 iframe 清单只有广告 / about:blank / (no src)）。
    xdotool 点空 div 自然无效。这里用站点 env 里的 sitekey 调 turnstile.render()
    把 widget 真正挂到弹窗容器上，再让原有的 xdotool 点击流程去点它。
    返回：RENDERED:<id> / ALREADY / NO_SITEKEY / NO_API / ERR:...
    """
    try:
        sitekey = None
        try:
            sitekey = sb.execute_script(r"""
                try {
                    var env = window.PUBLIC_TURNSTILE_SITE_KEY || null;
                    if (env) return env;
                } catch (e0) {}
                var el = document.querySelector('[data-sitekey]');
                if (el) return el.getAttribute('data-sitekey');
                var m = String(document.documentElement.outerHTML)
                    .match(/0x4AAAAAAA[0-9A-Za-z_-]+/);
                return m ? m[0] : null;
            """)
        except Exception:
            sitekey = None
        if not sitekey:
            # 账单页的 SvelteKit env 不暴露 window.PUBLIC_TURNSTILE_SITE_KEY（实测 NO_SITEKEY），
            # 但 sitekey 是站点公开固定值（登录页 HTML 里可读到），同一站点同一个。
            # 硬编码兜底，优先级排在动态发现之后。
            sitekey = "0x4AAAAAADQmbqPdInKayDXc"
            print("ℹ️ 弹窗 sitekey 改用站点公开固定值兜底: 0x4AAAAAADQmbqPdInKayDXc")

        # sitekey 直接嵌进 JS 字符串（不用 execute_script 的 arguments 传参）
        js = r"""
            try {
                if (!window.turnstile || typeof window.turnstile.render !== 'function') {
                    return 'NO_API';
                }
                var box = document.querySelector('[id*="cf-chl"]');
                if (!box) {
                    box = document.createElement('div');
                    box.id = 'bh-renew-ts-box';
                    box.className = 'cf-turnstile';
                    box.style.cssText = 'position:fixed;left:20px;bottom:20px;z-index:2147483000;';
                    (document.body || document.documentElement).appendChild(box);
                }
                // 已有 iframe 就别重复渲染
                if (box.querySelector('iframe')) return 'ALREADY';
                var inp = document.querySelector('input[name="cf-turnstile-response"]');
                if (inp && inp.value) return 'ALREADY_TOKEN';
                box.innerHTML = '';
                var wid = null;
                try {
                    wid = window.turnstile.render(box, {
                        sitekey: '__SITEKEY__',
                        appearance: 'always',
                        execution: 'render',
                        callback: function(tok) {
                            try {
                                window.__bh_ts_token = tok;
                                var i = document.querySelector('input[name="cf-turnstile-response"]');
                                if (i) { i.value = tok; i.dispatchEvent(new Event('input', {bubbles:true})); }
                            } catch (ee) {}
                        },
                        'error-callback': function(err) {
                            window.__bh_ts_err = String(err);
                        }
                    });
                } catch (er) {
                    return 'RENDER_THROW:' + String((er && er.message) || er).slice(0, 120);
                }
                window.__bh_ts_wid = wid;
                var _rs = '';
                try { _rs = String(window.turnstile.render).slice(0, 80); } catch (ee) {}
                var _rl = -1;
                try { _rl = window.turnstile.render.length; } catch (ee2) {}
                return 'RENDERED:' + wid + ' boxKids=' + box.children.length
                    + ' boxHtmlLen=' + (box.innerHTML || '').length
                    + ' renderSrc=' + _rs + ' renderLen=' + _rl;
            } catch (e) {
                return 'ERR:' + String((e && e.message) || e).slice(0, 120);
            }
        """.replace("__SITEKEY__", sitekey)
        ret = sb.execute_script(js)
        return str(ret)
    except Exception as e:
        return f"ERR:{e}"


def login_via_cdp(sb) -> tuple[bool, str, str, str]:
    """用 CDP 完成密码登录；确认到账单页后恢复 WebDriver 给续期流程使用。

    返回：(login_ok, current_url, current_title, login_error)
    登录阶段 WebDriver 保持断开，避免 Turnstile 看到持续连接的自动化驱动。
    """
    current_url, current_title = "", ""
    try:
        print("🐙 登录阶段启用 CDP 隐身模式（WebDriver 断开）")
        # 2026-12-24：直接冷启动进 /login 时 Cloudflare 不签发 Turnstile token
        # （webdriver=False 也无 iframe，说明不是 WebDriver 标志问题）。
        # 手动浏览器能成功是因为先经过了首页等页面建立了正常会话 Cookie。
        # 因此先访问首页预热，再进登录页，让 Cloudflare 看到的是"正常浏览后登录"。
        sb.activate_cdp_mode(BASE_URL + "/")
        sb.sleep(6)
        preheat = cdp_turnstile_state(sb)
        print(f"🏠 首页预热完成: cookieCount={preheat.get('cookieCount')} "
              f"readyState={preheat.get('readyState')}")

        sb.activate_cdp_mode("https://bot-hosting.net/login")
        sb.sleep(4)
        # 预热后若登录页仍未渲染出 Turnstile 容器，刷新一次重新触发渲染
        warmup_state = cdp_turnstile_state(sb)
        if warmup_state.get("hasWidget") and not warmup_state.get("frameCount"):
            print("🔁 登录页已加载但 Turnstile 未渲染，刷新一次重试")
            try:
                sb.cdp.reload(ignore_cache=True)
            except Exception:
                sb.activate_cdp_mode("https://bot-hosting.net/login")
            sb.sleep(6)

        if not sb.is_element_present('input[type="email"]'):
            raise RuntimeError("登录页未出现邮箱输入框")
        print("📧 填写邮箱...")
        sb.type('input[type="email"]', EMAIL)
        sb.sleep(1)

        if not sb.is_element_present('input[type="password"]'):
            print("↪️ 两步式登录：点 Continue with email，等密码框")
            continue_selector = (
                'button:contains("Continue with email")'
                if sb.is_element_present('button:contains("Continue with email")')
                else 'button[type="submit"]'
            )
            sb.click(continue_selector)
            sb.sleep(5)

            waited = 0
            ts_clicks = 0
            while waited < 25 and not sb.is_element_present('input[type="password"]'):
                state = cdp_turnstile_state(sb)
                if (state.get("frameCount") and not state.get("tokenLen")
                        and ts_clicks < 3):
                    ts_clicks += 1
                    print(f"🛡️ CDP 处理第 {ts_clicks} 次登录验证")
                    sb.solve_captcha()
                    sb.sleep(3)
                sb.sleep(1)
                waited += 1
            print(f"⏳ 等待密码框 {waited} 秒，"
                  f"当前{'已出现' if sb.is_element_present('input[type=\"password\"]') else '仍未出现'}")

        if not sb.is_element_present('input[type="password"]'):
            raise RuntimeError("Continue 后未出现密码输入框")

        print("🔑 填写密码...")
        sb.type('input[type="password"]', PASSWORD)
        sb.sleep(2)

        # 站点是 SvelteKit + JS 显式渲染：DOM 里没有 .cf-turnstile/[data-sitekey]，
        # hidden input 的 id（cf-chl-widget-xxxx_response）是从 input id 倒推的假 widgetId，
        # 之前 execute(widgetId) 不报错但对不存在的 widget 空转，没任何效果。
        # 因此这里改为：先用站点 env 里的 sitekey 真正 turnstile.render() 一个可见 widget，
        # 让 Cloudflare 实际签发 token；只有 render 不可用时才退回 execute()。
        state = cdp_turnstile_state(sb)
        render_result = "NOT_NEEDED"
        if not state.get("tokenLen"):
            render_result = cdp_render_turnstile(sb)
            print(f"🔧 显式 render Turnstile → {render_result}")
            sb.sleep(8)

        if not state.get("tokenLen") and not state.get("frameCount") \
                and not render_result.startswith("RENDERED"):
            # render 不可用（或已渲染但无 token）时的兜底：尝试 execute 站点已有 widget
            exec_result = cdp_execute_turnstile(sb)
            print(f"🔧 触发站点 Turnstile execute → {exec_result}")
            sb.sleep(6)
        else:
            exec_result = "SKIPPED_BY_RENDER"

        for attempt in range(1, 6):
            state = cdp_turnstile_state(sb)
            print(f"🧪 提交前 CDP 验证状态 {attempt}: {state}")
            if state.get("tokenLen"):
                break
            if state.get("frameCount"):
                # 真实 iframe 已出现：让 Cloudflare 客户端跑完挑战
                sb.solve_captcha()
                sb.sleep(5)
            elif attempt == 1 and render_result.startswith("RENDERED"):
                sb.sleep(6)
            elif attempt == 1 and exec_result.startswith("EXECUTED"):
                sb.sleep(5)
            else:
                sb.sleep(3)

        state = cdp_turnstile_state(sb)
        if not state.get("tokenLen") and not state.get("frameCount"):
            print("⚠️ 提交前仍无 token/iframe，按 execute/interaction-only 流程做一次真实提交")

        print("🖱️ 提交登录按钮（CDP）")
        sb.click('button[type="submit"]')
        sb.sleep(3)

        # 提交后才出现 Cloudflare 质询的情况：持续观察 URL、iframe 和 token。
        previous_url = ""
        for attempt in range(1, 6):
            current_url = sb.get_current_url()
            state = cdp_turnstile_state(sb)
            print(f"🧪 提交后 CDP 状态 {attempt}: url={current_url} state={state}")
            if "billings" in current_url or "error=" in current_url:
                break
            if current_url != previous_url or state.get("frameCount") or state.get("tokenLen"):
                sb.solve_captcha()
                sb.sleep(5)
            else:
                sb.sleep(3)
            previous_url = current_url

        if "billings" not in current_url:
            try:
                sb.save_screenshot("login_cdp_post_submit.png")
                print("📸 已保存提交后现场: login_cdp_post_submit.png")
            except Exception:
                pass

        current_url = sb.get_current_url()
        current_title = sb.get_page_title()
        print(f"📝 登录跳转后: {current_url} | {current_title}")

        if not ("billings" in current_url and "/login" not in current_url):
            for path in BILLINGS_PATHS:
                print(f"🌐 访问 {BASE_URL}{path} ...")
                sb.goto(BASE_URL + path)
                sb.sleep(4)
                current_url = sb.get_current_url()
                current_title = sb.get_page_title()
                print(f"📝 当前URL: {current_url}, Title: {current_title}")
                if "billings" in current_url and "/login" not in current_url:
                    break

        login_ok = ("billings" in current_url and "/login" not in current_url
                    and "error=" not in current_url)
        if not login_ok:
            try:
                sb.save_screenshot("login_cdp_result.png")
                print("📸 已保存 CDP 登录结果截图: login_cdp_result.png")
            except Exception:
                pass
        if login_ok:
            print("✅ CDP Password 登录成功，正在恢复 WebDriver 用于续期流程...")
            sb.connect()
            print("🔌 WebDriver 已恢复")
            return True, current_url, current_title, ""

        error = "CDP 登录后仍未到达账单页"
        m_err = re.search(r"[?&]error=([^&]+)", current_url)
        if m_err:
            error = f"CDP 登录后返回 error={m_err.group(1)}"
        return False, current_url, current_title, error
    except Exception as e:
        login_error = f"{type(e).__name__}: {str(e)[:180]}"
        try:
            current_url = sb.get_current_url()
        except Exception:
            pass
        try:
            current_title = sb.get_page_title()
        except Exception:
            pass
        print(f"🧪 CDP 登录异常现场: {cdp_turnstile_state(sb)}")
        try:
            sb.save_screenshot("login_cdp_failed.png")
            print("📸 已保存 CDP 登录失败截图: login_cdp_failed.png")
        except Exception:
            pass
        return False, current_url, current_title, login_error


def solve_turnstile_click(sb, timeout=120, tag="Turnstile") -> bool:
    """4-tier 轮换点击 + token 判定（2026-12-28 参考上游 12-26 成功版）。

    与上游同思路、本地实现：
    - tier0: driver.uc_gui_click_captcha()（SeleniumBase 官方 pyautogui 真实点击）
    - tier1: sb.cdp.solve_captcha()（CDP 可信点击）
    - tier2: click_turnstile_by_xdotool()（本地主力，xdotool 坐标点击）
    - tier3: sb.cdp.click_captcha()（兜底）
    每轮换一种方式（attempt % 4），点完等「基础间隔 + 随机抖动」。
    以「隐藏域 token 出现」为判定；组件未渲染时不盲点，只等 token。
    """
    if turnstile_token(sb):
        print(f"✅ {tag} token 已就绪（无需点击）")
        return True

    deadline = time.time() + timeout
    next_click = time.time() + 8          # 首次点击前等 8 秒，给组件渲染时间
    clicks = 0
    attempts = 0
    while time.time() < deadline:
        if turnstile_token(sb):
            print(f"✅ {tag} 已通过（已获取 token）")
            return True
        if time.time() >= next_click:
            clicks += 1
            # 时区覆盖可能在点击/重连后丢失 → 每轮重设
            try:
                sb.execute_cdp_cmd("Emulation.setTimezoneOverride",
                                   {"timezoneId": _IP_TZ})
            except Exception:
                pass
            # 2026-12-31 纠正：上一轮把「必须真有 iframe 才点」的门加得太死 ——
            # 结果登录页 iframe 一直没渲染（frameCount=0），90 秒里一次都没点。
            # 而 12-29 成功那次：tier0（uc_gui_click_captcha）/ tier1（cdp.solve_captcha）
            # **在没有 iframe 的情况下也能成功**（它们内部自己找 captcha）。
            # 所以：只要有「环节容器」（.cf-turnstile / [id*=cf-chl] / input）就允许 tier0/1/3；
            # 只有 tier2（xdotool 坐标点击）确实需要 iframe 才有效。
            has_widget = False
            try:
                has_widget = bool(sb.execute_script(
                    "return document.querySelector("
                    "'input[name=\"cf-turnstile-response\"], .cf-turnstile, [id*=\"cf-chl\"], "
                    "iframe[src*=\"challenges.cloudflare.com\"], iframe[src*=\"turnstile\"]')"
                    " !== null;"))
            except Exception:
                pass
            has_iframe = False
            try:
                has_iframe = bool(sb.execute_script(
                    "return document.querySelector("
                    "'iframe[src*=\"challenges.cloudflare.com\"], iframe[src*=\"turnstile\"]')"
                    " !== null;"))
            except Exception:
                pass
            if has_widget:
                tier = attempts % 4
                attempts += 1
                try:
                    if tier == 0:
                        sb.uc_gui_click_captcha()
                        print(f"🖱️ 第 {clicks} 轮 tier0: uc_gui_click_captcha")
                    elif tier == 1:
                        if hasattr(sb, "cdp") and hasattr(sb.cdp, "solve_captcha"):
                            sb.cdp.solve_captcha()
                            print(f"🖱️ 第 {clicks} 轮 tier1: cdp.solve_captcha")
                    elif tier == 2:
                        if has_iframe:
                            click_turnstile_by_xdotool(sb)
                            print(f"🖱️ 第 {clicks} 轮 tier2: xdotool")
                        else:
                            print(f"⏳ 第 {clicks} 轮 tier2 跳过：没有 iframe，xdotool 不可用")
                    else:
                        if hasattr(sb, "cdp") and hasattr(sb.cdp, "click_captcha"):
                            sb.cdp.click_captcha()
                            print(f"🖱️ 第 {clicks} 轮 tier3: cdp.click_captcha")
                except Exception as e:
                    print(f"⚠️ 第 {clicks} 轮 tier{tier} 出错: {e}")
            else:
                print(f"⏳ {tag} 组件尚未渲染，不盲点，等待 token...")
            next_click = time.time() + 10 + random.uniform(0, 3)
        time.sleep(2)
    ok = bool(turnstile_token(sb))
    print(f"{'✅' if ok else '❌'} {tag} {'已通过' if ok else '未通过'}")
    return ok


def login_via_password(sb) -> tuple[bool, str, str, str]:
    """2026-12-28 参考上游 12-26 成功版：普通 SeleniumBase + 密码登录 + 4-tier 点击。

    上游成功路径要点（本地化实现）：
    1. 普通模式 sb.open（不开 CDP，WebDriver 保持连接 —— 和上游一致）；
    2. 进 /login 后先点「Continue with email」按钮（button[type=submit]），再填邮箱+密码；
    3. 等站点自己的 Turnstile 出现（不是我们手动 render），再用 4-tier 点击去过；
    4. 提交登录按钮 → 验证是否到 /dash/billings。
    返回：(login_ok, current_url, current_title, login_error)
    """
    current_url, current_title = "", ""
    try:
        print("🚀 密码登录（上游 12-26 成功路径：普通模式 + 4-tier 点击）")
        sb.open(f"{BASE_URL}/login")
        sb.wait_for_ready_state_complete()
        try:
            sb.execute_cdp_cmd("Emulation.setTimezoneOverride",
                               {"timezoneId": _IP_TZ})
        except Exception:
            pass
        sb.sleep(5)

        # 上游：先点「Continue with email」按钮再填（两步式里先展开表单）
        try:
            if sb.is_element_present('button[type="submit"]'):
                sb.click('button[type="submit"]')
                sb.sleep(10)
        except Exception:
            pass

        print("📧 填写邮箱...")
        sb.input('input[type="email"]', EMAIL)
        sb.sleep(2)
        print("🔑 填写密码...")
        sb.input('input[type="password"]', PASSWORD)
        sb.sleep(4)

        # 等站点自己的 Turnstile 出现（轮询最多 12s，上游同款 wait_turnstile_present）
        has_ts = False
        for _ in range(12):
            try:
                has_ts = bool(sb.execute_script(
                    "return document.querySelector("
                    "'input[name=\"cf-turnstile-response\"], "
                    "iframe[src*=\"challenges.cloudflare.com\"], .cf-turnstile') !== null;"))
            except Exception:
                has_ts = False
            if has_ts:
                break
            sb.sleep(1)
        print(f"🔎 登录页是否出现 Turnstile: {has_ts}")
        if has_ts:
            solve_turnstile_click(sb, timeout=120, tag="登录Turnstile")
        else:
            print("ℹ️ 未检测到 Turnstile，直接提交")

        print("🖱️ 提交登录按钮")
        sb.click('button[type="submit"]')
        sb.sleep(6)
        sb.wait_for_ready_state_complete()

        sb.open(f"{BASE_URL}/dash/billings")
        sb.wait_for_ready_state_complete()
        sb.sleep(3)
        current_url = sb.get_current_url()
        current_title = sb.get_page_title()
        print(f"📝 当前URL: {current_url}, Title: {current_title}")
        if "billings" in current_url and "/login" not in current_url and "error=" not in current_url:
            print("✅ Password 登录成功，已到达账单页")
            return True, current_url, current_title, ""

        # 未到账单页：再试一次账单路径
        for path in BILLINGS_PATHS:
            try:
                sb.open(BASE_URL + path)
                sb.wait_for_ready_state_complete()
                sb.sleep(2)
                current_url = sb.get_current_url()
                if "billings" in current_url and "/login" not in current_url:
                    return True, current_url, sb.get_page_title(), ""
            except Exception:
                pass
        err = "Password 登录后仍未到达账单页"
        m = re.search(r"[?&]error=([^&]+)", current_url)
        if m:
            err = f"Password 登录后返回 error={m.group(1)}"
        return False, current_url, current_title, err
    except Exception as e:
        return False, current_url, current_title, f"{type(e).__name__}: {str(e)[:150]}"


# 主流程
def main():
    global _IP_TZ
    print("#" * 25)
    print("   Bot-hosting 自动续期")
    print("#" * 25)

    IS_PROXY = os.environ.get("IS_PROXY", "false").lower() == "true"
    PROXY_SERVER = os.environ.get("PROXY_SERVER", "").strip() or "http://127.0.0.1:1080"
    HEADLESS = os.environ.get("HEADLESS", "false").lower() == "true" 

    # locale_code 固定 en-US：脚本所有选择器（Renew free plan / Renew in）都是英文文案，
    # 站点会按浏览器语言切换界面（弹窗中文版出现过「续期 4 天」）。
    # 不锁语言，等于把成败押在 runner 的默认 locale 上 —— 上游同样锁了 en-US。
    #
    # 2026-12-28 重要修正（对照上游 12-26 成功版 + 本轮日志）：
    # 之前加的 Windows UA 与 navigator.platform='Linux x86_64' 自相矛盾
    # （Turnstile 明确会看 platform 与 UA 的一致性）→ 反而暴露自动化。
    # 去掉 agent 伪装，回到 SeleniumBase 默认的 Linux Chrome UA（UA=Linux 与 platform 一致）。
    # window_size 保留（大视口更接近真人桌面，不影响 platform）。
    sb_kwargs = {
        "uc": True,
        "headless": HEADLESS,
        "locale_code": "en-US",
        "window_size": "1920,1080",
    }

    if IS_PROXY:
        print(f"🔗 挂载代理: {PROXY_SERVER}")
        sb_kwargs["proxy"] = PROXY_SERVER
    else:
        print("🍭 未使用代理，直连访问")

    # ── 2026-12-28 参考上游 12-26 成功版补的两项 ──
    # 1) 代理场景禁止 WebRTC 走直连 UDP —— 避免真实出口 IP 泄露、出口不一致。
    # 2) Linux/Xvfb 无 GPU，WebGL 上下文为 null —— 这是 Turnstile 判机器人的强信号。
    #    上游 12-26 在 Linux 侧用 SwiftShader 软件渲染补上 WebGL：
    #    swiftshader=True + --enable-unsafe-swiftshader（Chrome 132+ 必需）。
    chrome_args = []
    if IS_PROXY:
        chrome_args.append("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
    if os.name != "nt":
        sb_kwargs["swiftshader"] = True
        chrome_args.append("--enable-unsafe-swiftshader")
    if chrome_args:
        sb_kwargs["chromium_arg"] = chrome_args

    with SB(**sb_kwargs) as sb:
        try:
            ip = get_current_ip(PROXY_SERVER if IS_PROXY else "")
            print(f"📍 当前出口IP: {ip}")
        except Exception as e:
            print(f"⚠️ 获取出口 IP 失败: {e}")

        # 2026-12-28：时区改为「跟着出口 IP 走」（上游同思路：apply_timezone 对齐出口 IP）。
        # 之前写死 America/New_York，而出口 IP 是洛杉矶(FDCservers) → 时区与 IP 地理不符，
        # 反而是 Turnstile 会判的「不一致」信号。
        ip_tz = "UTC"
        try:
            ip_tz = detect_ip_timezone(ip, PROXY_SERVER if IS_PROXY else "")
            _IP_TZ = ip_tz
            print(f"🌏 按时区跟随出口IP: {ip_tz}")
            sb.execute_cdp_cmd("Emulation.setTimezoneOverride", {"timezoneId": ip_tz})
        except Exception as e:
            print(f"⚠️ 时区伪装失败（不影响主流程）: {e}")

        # 语言也用它强制锁定（站点按 Accept-Language 切界面，locale_code 已设 en-US，
        # 但 CDP 层面再压一次更保险）
        try:
            sb.execute_cdp_cmd("Network.setExtraHTTPHeaders", {
                "headers": {"Accept-Language": "en-US,en;q=0.9"}
            })
            print("🌐 Accept-Language 已锁定: en-US,en;q=0.9")
        except Exception as e:
            print(f"⚠️ Accept-Language 锁定失败（不影响主流程）: {e}")

        # 2026-12-24 B 方向「换指纹」：打印当前浏览器指纹，确认伪装是否生效
        try:
            print(f"🧬 浏览器指纹: {collect_fingerprint(sb)}")
        except Exception as e:
            print(f"⚠️ 指纹诊断失败: {e}")

        # 诊断：Turnstile 资源（challenges.cloudflare.com）能不能通。
        # 2026-12-23 起疑：iframe 不渲染 → 点 div 没反应 → token 读不到，可能是线路不通。
        try:
            check_turnstile_reachable(PROXY_SERVER if IS_PROXY else "")
        except Exception as e:
            print(f"⚠️ 可达性探测异常: {e}")

        login_ok = False
        login_error = "Password 登录失败"

        # ── 2026-12-28 调整：密码登录优先（上游 12-26 成功路径），Cookie 作备用 ──
        # 上游没用 Cookie，是账号密码 + SwiftShader 过的；所以把密码放到前面试。
        # 同时保留 Cookie（SESSION_TOKEN）作为密码失败后的备用通道。
        if EMAIL and PASSWORD:
            print("🚀 启动浏览器...")
            login_ok, current_url, current_title, login_error = login_via_password(sb)
            print(f"📝 当前URL: {current_url}, Title: {current_title}")

        # ── 备用：Cookie 注入（SESSION_TOKEN）──
        if not login_ok and SESSION_TOKEN:
            print("🍪 密码登录未成功，改用 Cookie（SESSION_TOKEN）注入")
            login_ok, current_url, current_title, login_error = login_via_cookie(sb)
            print(f"📝 当前URL: {current_url}, Title: {current_title}")

        # 旧 UC 断连实现保留为排查开关，需要设置 USE_LEGACY_UC_LOGIN=true 才会执行。
        if (not login_ok and EMAIL and PASSWORD
                and os.environ.get("USE_LEGACY_UC_LOGIN", "false").lower() == "true"):
            print("🚀 启动浏览器...")
            try:
                print("🌐 访问 https://bot-hosting.net/login")
                # 首屏加载时短暂断开 ChromeDriver，让站点脚本先独立初始化。
                # 普通 sb.open() 会让驱动在整个加载阶段保持连接，新版 Turnstile
                # 可能因此只生成隐藏 input，却始终不创建验证 iframe。
                sb.driver.uc_open_with_reconnect(
                    "https://bot-hosting.net/login", reconnect_time=5
                )
                sb.wait_for_ready_state_complete()
                sb.sleep(3)

                print(f"🔎 登录页按钮: {list_clickable(sb)}")

                # 首屏若连邮箱框都没有，说明又改版了 —— 先点可能存在的「登录」入口
                if not sb.is_element_present('input[type="email"]'):
                    print("ℹ️ 首屏未见邮箱框，尝试找登录入口...")
                    for entry in ('a:contains("Log in")', 'a:contains("Sign in")',
                                  'button:contains("Log in")', 'button:contains("Sign in")'):
                        try:
                            if sb.is_element_present(entry):
                                sb.click(entry)
                                sb.sleep(3)
                                print(f"↪️ 点了入口: {entry}")
                                break
                        except Exception:
                            continue

                # step 1：填邮箱
                print("📧 填写邮箱...")
                sb.input('input[type="email"]', EMAIL)
                sb.sleep(1)

                # 若页面上还看不到密码框 → 说明是「两步式」，先点 Continue with email
                if not sb.is_element_present('input[type="password"]'):
                    print("↪️ 两步式登录：先点 Continue with email，再等密码框")
                    try:
                        # Continue 会动态创建密码框和 Turnstile。uc_click 先安排点击，
                        # 再断开 ChromeDriver 8 秒；页面在无人接管的状态下完成初始化，
                        # 随后自动重连。不要在这里改回普通 sb.click()。
                        continue_selector = (
                            'button:contains("Continue with email")'
                            if sb.is_element_present('button:contains("Continue with email")')
                            else 'button[type="submit"]'
                        )
                        sb.driver.uc_click(continue_selector, reconnect_time=8)
                    except Exception as e:
                        print(f"⚠️ 点 Continue with email 失败: {e}")

                    # 等密码框出现。密码框可能被 Turnstile 挡住 —— 点了 Continue 后
                    # 页面先弹验证，过了才渲染密码框（2026-12-23 #114 的失败点）。
                    # 故等待期间：若发现 Turnstile iframe 且还没过，就点一下它，再继续等。
                    waited = 0
                    ts_clicks = 0
                    while waited < 25 and not sb.is_element_present('input[type="password"]'):
                        # 顺手处理验证码（点完再等 10 秒）
                        if ts_clicks < 3 and sb.execute_script(
                                "return !!document.querySelector("
                                "'iframe[src*=\"challenges.cloudflare.com\"], .cf-turnstile, "
                                "[id*=\"cf-chl\"]');"):
                            ts_clicks += 1
                            if click_turnstile_by_xdotool(sb):
                                print(f"🖱️ 等待密码框期间点了第 {ts_clicks} 次 Turnstile")
                            time.sleep(2)
                        sb.sleep(1)
                        waited += 1
                    print(f"⏳ 等待密码框 {waited} 秒（点了 {ts_clicks} 次验证），"
                          f"当前{'已出现' if sb.is_element_present('input[type=\"password\"]') else '仍未出现'}")

                print(f"🔎 展开后表单页按钮: {list_clickable(sb)}")
                print("🔑 填写密码...")
                sb.input('input[type="password"]', PASSWORD)
                sb.sleep(3)

                # 新版登录页必须让站点自己的 Turnstile 完成初始化。
                # 不再手工 turnstile.render()：那只会再创建一个同样没有 iframe 的
                # 空控件，还会污染站点原有 widget 状态。先看真实 frame，而不是只看
                # window.turnstile / hidden input 是否存在。
                tok = wait_turnstile_token(sb, timeout=8)
                ts_state = turnstile_page_state(sb)
                print(f"🧪 Turnstile 初始状态: {ts_state}")

                # Continue 后若仍只有空容器，给页面一次「无 ChromeDriver 连接」的
                # 恢复窗口。浏览器和 JavaScript 不会关闭，10 秒后自动重连。
                if (not tok and ts_state.get("hasWidget")
                        and not ts_state.get("frameCount")):
                    print("🔄 验证 iframe 未创建，断开驱动 10 秒让控件自行恢复...")
                    try:
                        sb.driver.reconnect(timeout=10)
                        sb.wait_for_ready_state_complete()
                    except Exception as e:
                        raise RuntimeError(f"Turnstile 断连恢复失败: {e}") from e
                    tok = wait_turnstile_token(sb, timeout=8)
                    ts_state = turnstile_page_state(sb)
                    print(f"🧪 Turnstile 恢复后状态: {ts_state}")
                ts_attempts = 0

                # 只有真实 Cloudflare iframe 存在时才点击。空 div 点多少次都不会
                # 产生 token，反而增加风控信号。正常交互最多 4 次、约 45 秒。
                if not tok and ts_state.get("frameCount"):
                    deadline = time.time() + 45
                    while time.time() < deadline and ts_attempts < 4:
                        ts_state = turnstile_page_state(sb)
                        if not ts_state.get("frameCount"):
                            break
                        ts_attempts += 1
                        clicked = click_turnstile_by_xdotool(sb)
                        if not clicked:
                            try:
                                sb.uc_gui_click_captcha()
                            except Exception as e:
                                print(f"⚠️ 第 {ts_attempts} 次备用点击出错: {e}")
                        tok = wait_turnstile_token(sb, timeout=8)
                        if tok:
                            print(f"✅ 第 {ts_attempts} 次真实点击后 token 就绪")
                            break
                        print(f"⏳ 第 {ts_attempts} 次点击后仍未读到 token")
                    ts_state = turnstile_page_state(sb)

                if tok:
                    print(f"✅ Turnstile token 就绪（{tok[:10]}… 长度 {len(tok)}）")
                    sync_turnstile_token_to_page(sb, tok)
                elif ts_state.get("hasWidget") and not ts_state.get("frameCount"):
                    # 这种现场已经连续多次得到 error=disconnect。空容器提交没有
                    # 意义，直接留下截图与真实状态，避免把问题误报到账号/密码上。
                    log_turnstile_failure(sb, ts_state)
                    raise RuntimeError(
                        "Turnstile 验证 iframe 未创建；已停止无效提交。"
                        "若断连恢复后仍复现，需更换更干净的出口或运行环境"
                    )
                elif ts_state.get("frameCount"):
                    print("⚠️ iframe 存在但未读到 token，保留一次真实提交以验证服务端结果")
                else:
                    print("ℹ️ 页面未要求 Turnstile，直接提交登录")

                sb.sleep(1)
                # 提交同样安排在断连窗口内执行，避免登录请求触发新的环境检测。
                sb.driver.uc_click('button[type="submit"]', reconnect_time=6)
                print("🖱️ 提交登录按钮（UC 断连模式）")
                sb.sleep(6)
                sb.wait_for_ready_state_complete()

                current_url = open_billings(sb)
                current_title = sb.get_title()
                print(f"📝 当前URL: {current_url}, Title: {current_title}")

                if ("billings" in current_url and "/login" not in current_url
                        and "error=" not in current_url):
                    login_ok = True
                    print("✅ Password 登录成功, 当前已到达账单页")
                else:
                    # 把失败原因码与页面提示抓出来，否则只看到「未到达账单页」无从下手
                    m_err = re.search(r"[?&]error=([^&]+)", current_url)
                    if m_err:
                        code = m_err.group(1)
                        hint = {
                            "disconnect": "会话/第三方授权被中断 —— 常见于点错登录方式或 Turnstile token 未生效",
                            "invalid_credentials": "邮箱或密码不正确",
                            "access_denied": "账号被拒绝或未完成邮箱验证",
                        }.get(code, "未收录的错误码")
                        print(f"🔍 失败原因码: {code} —— {hint}")
                    for sel in ('[role="alert"]', '.text-red-500', '[class*="error"]', '.alert'):
                        try:
                            if sb.is_element_present(sel):
                                txt = sb.get_text(sel).strip()
                                if txt:
                                    print(f"📄 页面提示: {txt[:200]}")
                                    break
                        except Exception:
                            pass
                    print(f"❌ Password 登录后仍未到达账单页，当前URL: {current_url}")
            except Exception as e:
                login_error = f"{type(e).__name__}: {str(e)[:140]}"
                print(f"❌ Password 登录过程异常: {login_error}")

        if not login_ok:
            send_telegram_message(format_notification("❌ 登录失败", error=login_error))
            return

        sb.sleep(2)
        try:
            if dismiss_adblock_modal(sb):
                # 关完弹窗刷新一下内容
                sb.sleep(2)
        except Exception as e:
            print(f"⚠️ 关闭弹窗流程异常: {e}")

        # 提取当前到期日期（优先 DOM 的 st-meta，比全文正则抗改版）
        sb.sleep(2)
        page_source = sb.get_page_source()
        current_expiry = get_expiry_from_dom(sb) or extract_expiry_date(page_source)
        if current_expiry:
            print(f"📅 当前到期日期: {current_expiry}")
        else:
            print("⚠️ 未能提取当前到期日期")

        # 寻找外部续期按钮
        outer_renew_selector = None
        countdown_text = None

        # 页面级倒计时优先判定：
        # 冷却期内页面上一定存在 "Renew in HH:MM:SS" 或 "Renewal cooldown HH:MM:SS"。
        # 只要出现，就说明还没到可续期时间，直接走「未到时间」分支 ——
        # 避免被宽泛选择器误匹配到别的元素，把冷却期内的按钮当成可点。
        page_html = sb.get_page_source()
        page_cd = re.search(CD_RE, page_html)
        if page_cd:
            countdown_text = page_cd.group(1)
            print(f"⏳ 页面显示倒计时 {countdown_text}，判定为未到续期时间")

        # 选择器顺序：精确的排前面。
        # 旧的 [class*="renew"] / button:contains("Renew") 过于宽泛，容易命中非续期元素，
        # 上游 2026-11-12 已把它们删掉，这里同步收紧。
        # 2026-12-24：站点按 IP 地理位置决定界面语言（新加坡 IP → 中文「续期免费套餐」，
        # 美国 IP → 英文 Renew free plan），所以选择器与文本判断必须中英双语。
        possible_selectors = [
            'button:contains("Renew free plan")',
            'type:button("Renew free plan")',
            'button:contains("Renew")',
            'a:contains("Renew")',
            'button:contains("续期免费套餐")',
            'type:button("续期免费套餐")',
            'button:contains("续期")',
            'a:contains("续期")',
        ]

        # 已从页面文本里读到倒计时，就不再找按钮，直接走「未到时间」分支
        for selector in ([] if countdown_text else possible_selectors):
            try:
                if sb.is_element_visible(selector):
                    button_text = sb.get_text(selector)
                    m_cd = re.search(CD_RE, button_text)
                    if m_cd:
                        countdown_text = m_cd.group(1)
                        break
                    # 中英双语：「续期 4 天」是可点的；「Renew in … / 续期倒计时…」不可点
                    _is_renew_btn = (
                        ("Renew" in button_text and "in" not in button_text.lower())
                        or ("续期" in button_text and "倒计时" not in button_text
                            and "后" not in button_text)
                    )
                    if _is_renew_btn:
                        outer_renew_selector = selector
                        print(f"✅ 续期按钮可用: '{button_text}'")
                        break
            except Exception:
                pass

        # 点击外部续期按钮等待弹窗
        if outer_renew_selector:
            print("🔄 点击外部续期按钮，等待验证窗口...")
            try:
                sb.sleep(2)
                # 点续期按钮前再确认一次广告弹窗没有重新冒出来（它会挡住点击）
                try:
                    dismiss_adblock_modal(sb)
                except Exception:
                    pass
                sb.click(outer_renew_selector)
                sb.sleep(15)  # 等待模态框加载，可能因网络因素加载慢
            except Exception as e:
                print(f"❌ 点击外部按钮失败: {e}")
                send_telegram_message(format_notification("❌ 续期失败", error="点击外部续期按钮出错"))
                return

            # 2026-12-29：点外部续期按钮后可能盖着 Google 广告弹窗（全屏 iframe）。
            # 实测：xdotool 点 Turnstile 的坐标落到了广告上 → 页面被带到游戏列表页。
            # 先确保广告弹窗没盖住，否则后面的 Turnstile 点击会打偏。
            try:
                ensure_no_ad(sb, outer_renew_selector)
            except Exception as e:
                print(f"⚠️ 广告弹窗处理异常: {e}")

            # 处理弹窗中的 Turnstile
            # 判据同样不能过硬：token 读不到 ≠ 验证没通过（登录页已经用事实证伪）。
            # 所以这里做「尽量点通」：持续点验证框，直到弹窗里的续期按钮变成可点。
            #
            # 2026-12-16 事故：本地只点 3 轮（约 40 秒）就放弃，而站点验证需要更久。
            # 上游的做法是 solve_turnstile(timeout=90)，每 10 秒点一次、点满 90 秒。
            # 本地照此把等待拉到 90 秒，并且改用「主按钮是否可点」作为成功信号 ——
            # 因为 turnstile_token 在本站点永远是空串，不能拿它当判据。
            print("🔒 检测弹窗中的 Turnstile 验证...")
            # 2026-12-24 实测：setTimezoneOverride 在页面导航/刷新后会丢失（弹窗阶段又变回 UTC）。
            # 在弹窗前重设一次，让时区指纹保持一致。
            try:
                sb.execute_cdp_cmd("Emulation.setTimezoneOverride",
                                   {"timezoneId": _IP_TZ})
                print(f"🌏 弹窗阶段重新设置时区: {_IP_TZ}")
            except Exception:
                pass
            # 2026-12-24 B 方向：弹窗阶段的指纹诊断（确认时区/UA/WebGL 等是否保持一致）
            try:
                print(f"🧬 弹窗阶段指纹: {collect_fingerprint(sb)}")
            except Exception:
                pass

            # 2026-12-24：弹窗里的 Turnstile 容器是 356x71 的空 div，里面没有 iframe
            # （全页 iframe 只有广告 / about:blank）。和登录页同一类问题：widget 没渲染。
            # xdotool 点空 div 无效。这里先用站点 env 里的 sitekey 显式 render 出
            # 真 widget，再走原来的 xdotool 点击循环。
            # 注意：已能拿到 token（无感验证通过）就不需要 render。
            if not wait_turnstile_token(sb, timeout=8):
                render_ret = render_turnstile_in_modal(sb)
                print(f"🔧 弹窗显式 render Turnstile → {render_ret}")
                if render_ret.startswith("RENDERED"):
                    # 给 Cloudflare 时间对这个新 widget 签发 token / 建立 iframe
                    time.sleep(8)
                    try:
                        st = turnstile_page_state(sb)
                        print(f"🧪 弹窗 Turnstile 状态: {st}")
                        # 读 render 的错误回调：Cloudflare 可能已经报了错（如 600010 invalid sitekey）
                        try:
                            cberr = js_eval(sb, "return window.__bh_ts_err || '';")
                            if cberr:
                                print(f"🧪 Turnstile error-callback: {cberr}")
                            else:
                                print("🧪 Turnstile error-callback: (未触发)")
                        except Exception:
                            pass
                        if st.get("frameCount"):
                            print("🧪 弹窗 Turnstile iframe 已出现")
                    except Exception:
                        pass

            turnstile_passed = False
            # render 后 token 可能晚一点才到，给一个稍长的轮询窗口
            if wait_turnstile_token(sb, timeout=20):
                turnstile_passed = True
                print("✅ 弹窗 Turnstile token 已就绪（无需点击）")
            else:
                # 先看按钮是不是已经可点（有的会话无感验证已通过）。
                # 注意：SeleniumBase 的 execute_script 只允许「末尾单个 return」，
                # 中间位置 return 会报 SyntaxError: Illegal return statement
                # （2026-11-13 已踩过一次）。所以这里必须写成单出口表达式。
                JS_BTN_CLICKABLE = (
                    "const d=document.querySelector('div[role=\"dialog\"],[role=\"dialog\"]');"
                    "const b=d?d.querySelector('button.btn-primary'):null;"
                    "const ok=b?!b.disabled:false;"
                    "const r=b?b.getBoundingClientRect():{width:0,height:0};"
                    "return ok && r.width>0 && r.height>0;"
                )

                def _renew_btn_clickable() -> bool:
                    try:
                        return bool(js_eval(sb, JS_BTN_CLICKABLE))
                    except Exception:
                        return False

                # 2026-12-28 参考上游 12-26 成功版：每轮换一种「点击方式」（4-tier 轮换），
                # 不重复同一个，避免同方式连点无效还把验证节奏弄乱。
                # tier0: driver.uc_gui_click_captcha（SeleniumBase 官方 pyautogui 真实点击）
                # tier1: sb.cdp.solve_captcha（CDP 可信点击）
                # tier2: xdotool 坐标点击（本地主力，能穿透 iframe）
                # tier3: sb.cdp.click_captcha（兜底）
                # 并且等待用「基础间隔 + 随机抖动」，避免节奏过于规律。
                deadline = time.time() + 120
                attempt = 0
                while time.time() < deadline:
                    if _renew_btn_clickable():
                        turnstile_passed = True
                        print(f"✅ 续期按钮已可点（第 {attempt} 次点击后），验证通过")
                        break
                    tier = attempt % 4
                    attempt += 1
                    # 时区覆盖可能在点击/重连后丢失 → 每轮重设（上游同款）
                    try:
                        sb.execute_cdp_cmd("Emulation.setTimezoneOverride",
                                           {"timezoneId": _IP_TZ})
                    except Exception:
                        pass
                    # 2026-12-29：每轮点之前先看广告弹窗有没有冒出来（它会盖住 Turnstile，
                    # xdotool 的坐标会打到广告上）。有就先关掉。
                    try:
                        if is_ad_vignette(sb):
                            print("🖼️ 检测到广告弹窗，先关掉再点 Turnstile")
                            ensure_no_ad(sb)
                    except Exception:
                        pass
                    # 2026-12-31 纠正：同登录路径 —— 只要「有容器」就允许 tier0/1/3；
                    # 只有 tier2（xdotool 坐标点击）需要真的有 iframe。
                    has_widget = False
                    try:
                        has_widget = bool(sb.execute_script(
                            "return document.querySelector("
                            "'input[name=\"cf-turnstile-response\"], .cf-turnstile, [id*=\"cf-chl\"], "
                            "iframe[src*=\"challenges.cloudflare.com\"], iframe[src*=\"turnstile\"]')"
                            " !== null;"))
                    except Exception:
                        pass
                    has_iframe = False
                    try:
                        has_iframe = bool(sb.execute_script(
                            "return document.querySelector("
                            "'iframe[src*=\"challenges.cloudflare.com\"], iframe[src*=\"turnstile\"]')"
                            " !== null;"))
                    except Exception:
                        pass
                    clicked = False
                    if has_widget:
                        try:
                            if tier == 0:
                                sb.uc_gui_click_captcha()
                                clicked = True
                                print(f"🖱️ 第 {attempt} 轮 tier0: uc_gui_click_captcha")
                            elif tier == 1:
                                if hasattr(sb, "cdp") and hasattr(sb.cdp, "solve_captcha"):
                                    sb.cdp.solve_captcha()
                                    clicked = True
                                    print(f"🖱️ 第 {attempt} 轮 tier1: cdp.solve_captcha")
                            elif tier == 2:
                                if has_iframe:
                                    clicked = click_turnstile_by_xdotool(sb)
                                    print(f"🖱️ 第 {attempt} 轮 tier2: xdotool = {clicked}")
                                else:
                                    print(f"⏳ 第 {attempt} 轮 tier2 跳过：没有 iframe，xdotool 不可用")
                            else:
                                if hasattr(sb, "cdp") and hasattr(sb.cdp, "click_captcha"):
                                    sb.cdp.click_captcha()
                                    clicked = True
                                    print(f"🖱️ 第 {attempt} 轮 tier3: cdp.click_captcha")
                        except Exception as e:
                            print(f"⚠️ 第 {attempt} 轮 tier{tier} 点击出错: {e}")
                    else:
                        print(f"⏳ 弹窗 Turnstile 容器尚未渲染，不盲点，等待...")
                    # 点完等「基础间隔 + 随机抖动」，再回轮询
                    time.sleep(10 + random.uniform(0, 3))
                    if time.time() >= deadline:
                        break
                    if _renew_btn_clickable():
                        turnstile_passed = True
                        print(f"✅ 续期按钮已可点，验证通过（共点 {attempt} 次）")
                        break
                    # 每轮也顺手看 token 是否自动出现（无感模式）
                    if turnstile_token(sb):
                        turnstile_passed = True
                        print(f"✅ 弹窗 Turnstile token 已就绪（第 {attempt} 轮）")
                        break

                if not turnstile_passed:
                    print("⚠️ 90 秒内未等到按钮可点 —— 仍继续尝试点击（可能本就不需要验证）")

            # ── 点击续期按钮（2026-11-09 改版适配）──
            # 站点在 11-07 → 11-09 之间改版：弹窗改为中文「续期 4 天」，
            # 并把流程拆成「1 人机验证 → 通过后按钮才可用」两步。
            #
            # 本地原来用 button:contains("Renew for 4 days") 匹配文案，改版后页面
            # 仍残留含该英文的元素，click 不报错、日志打印「已点击」，但点击实际无效
            # —— 60 秒页面纹丝不动，后台到期日不动。11-09 两次失败皆出于此。
            #
            # 上游 eooce 的 11-09 运行（#187）成功，其做法是不看文案，用
            #     div[role="dialog"] button.btn-primary
            # 按「弹窗 + 主按钮」这个结构特征定位，语言和文案怎么改都不受影响。
            # 本地改为同样的主方案，文案匹配仅作兜底。
            #
            # 点击后必须校验后果：弹窗关闭 = 请求已发出；还在 = 点空了，重试。
            # 可见性判断用 getBoundingClientRect，不能用 offsetParent ——
            # 弹窗是 position:fixed，其子元素 offsetParent 恒为 null，会全部误判为隐藏。
            print("⏳ 等待续期按钮可用并点击...")
            time.sleep(5)

            DIALOG_BTN_SELECTORS = [
                'div[role="dialog"] button.btn-primary',   # 上游同款，首选
                'div[role="dialog"] .btn-primary',
                '[role="dialog"] button.btn-primary',
            ]

            # 2026-12-28 关键 bug：JS_VIS_HELPER 里是「顶层 const vis」，而 execute_script
            # 多次执行共享同一全局作用域 —— 第二次起就报
            #   SyntaxError: Identifier 'vis' has already been declared
            # → 弹窗按钮点击全部失败（本轮日志实证）。改为 IIFE 包裹，局部作用域。
            JS_VIS_HELPER = """
                const __vis = el => {
                    const r = el.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const s = getComputedStyle(el);
                    return s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0';
                };
                const __re = /(续期\\s*4\\s*天|Renew\\s*(for\\s*)?4\\s*days)/i;
            """
            JS_LIST_BUTTONS = "return (function(){" + JS_VIS_HELPER + """
                const btns = [...document.querySelectorAll('button')];
                return btns.filter(__vis).map(b => (b.textContent || '').trim()).filter(t => t.length > 0);
            })()"""
            JS_CLICK_BY_TEXT = "return (function(){" + JS_VIS_HELPER + """
                const btns = [...document.querySelectorAll('button')];
                const target = btns.find(b => __vis(b) && !b.disabled && __re.test(b.textContent || ''));
                let result = 'NOT_FOUND';
                if (target) {
                    target.click();
                    result = 'CLICKED:' + (target.textContent || '').trim();
                }
                return result;
            })()"""
            # 只查「弹窗内」的按钮是否还在，绝不能全页扫描 ——
            # 2026-11-09 实测页面上有两个 "Renew for 4 days"（弹窗一个、底部套餐区一个），
            # 全页扫描必然命中底部那个，导致弹窗已关闭也被判成「仍在」，白跑两轮重试。
            JS_DIALOG_BTN_EXISTS = "return (function(){" + JS_VIS_HELPER + """
                const dlg = document.querySelector('div[role="dialog"], [role="dialog"]');
                let exists = false;
                if (dlg) {
                    exists = [...dlg.querySelectorAll('button.btn-primary')].some(__vis)
                          || [...dlg.querySelectorAll('button')].some(b => __vis(b) && __re.test(b.textContent || ''));
                }
                return exists;
            })()"""

            try:
                visible_btns = js_eval(sb, JS_LIST_BUTTONS)
                if visible_btns is None:
                    visible_btns = []
                print(f"🔎 当前可见按钮共 {len(visible_btns)} 个：{visible_btns}")
            except Exception as e:
                print(f"⚠️ 枚举按钮失败: {e}")

            modal_button_clicked = False
            clicked_any = False
            for rnd in range(1, 4):
                # 主方案：CSS 定位弹窗主按钮，不看文案
                hit = False
                for sel in DIALOG_BTN_SELECTORS:
                    try:
                        if sb.is_element_visible(sel):
                            # 关键：按钮可能还在 disabled（验证未完成时是灰的），
                            # 直接 click 会「成功返回但什么也不发生」——
                            # 2026-12-16 事故就是这个：点了没反应，以为发了请求。
                            # 用 JS 判断 disabled，禁用就跳过，继续等验证。
                            # 2026-12-29：改用 js_eval + 把选择器嵌进字符串（不用 arguments 传参），
                            # 这样 CDP 模式回退也能用。
                            _sel_js = str(sel).replace("\\", "\\\\").replace("'", "\\'")
                            is_disabled = js_eval(sb,
                                "const b=document.querySelector('" + _sel_js + "');"
                                "return !b || b.disabled;")
                            if is_disabled:
                                print(f"⚠️ 第 {rnd} 轮 {sel} 仍是 disabled，等待验证完成")
                                hit = False
                                continue
                            sb.click(sel, timeout=5)
                            print(f"🖱️ 第 {rnd} 轮点击弹窗主按钮：{sel}")
                            hit = True
                            clicked_any = True
                            break
                    except Exception as e:
                        # 常见于按钮仍 disabled，点不动
                        print(f"⚠️ 第 {rnd} 轮点击 {sel} 失败: {str(e)[:90]}")
                        continue

                # 兜底：按中英文文案用 JS 触发
                if not hit:
                    try:
                        ret = js_eval(sb, JS_CLICK_BY_TEXT)
                        print(f"🖱️ 第 {rnd} 轮改用文案匹配点击 → {ret}")
                        if isinstance(ret, str) and ret.startswith("CLICKED"):
                            clicked_any = True
                    except Exception as e:
                        print(f"⚠️ 第 {rnd} 轮文案点击异常: {e}")

                time.sleep(6)

                # 先看到期日变没变：变了就是真成功，不必纠结弹窗关没关。
                try:
                    now_expiry = get_expiry_from_dom(sb) or extract_expiry_date(sb.get_page_source())
                    if now_expiry and current_expiry and now_expiry != current_expiry:
                        modal_button_clicked = True
                        print(f"✅ 到期日已更新为 {now_expiry}，续期已生效")
                        break
                except Exception:
                    pass

                try:
                    still_there = js_eval(sb, JS_DIALOG_BTN_EXISTS)
                except Exception:
                    still_there = True

                # 2026-12-28 防御：JS 返回 None（脚本异常/未返回值）不能当「弹窗已关闭」——
                # 上一轮 IIFE 缺 return 时就是这样误判成「已关闭」，白跑一轮。
                if still_there is None:
                    still_there = True
                if not still_there:
                    # 2026-12-29 防御：页面可能被广告带到别的页（实测被带到「游戏列表」页，
                    # 可见按钮变成 '展开全部 191 款游戏'）。先确认还在账单页才算「弹窗已关闭」。
                    try:
                        cur = sb.get_current_url() or ""
                    except Exception:
                        cur = ""
                    if "billings" not in cur:
                        print(f"⚠️ 弹窗消失但页面已不在账单页（当前URL: {cur}）—— 不算成功，重试")
                        still_there = True
                    else:
                        modal_button_clicked = True
                        print("✅ 弹窗已关闭，续期请求已发出")
                        break
                print(f"⚠️ 第 {rnd} 轮点击后弹窗仍在，判定未生效，重试")

            if not modal_button_clicked:
                if not clicked_any:
                    print("❌ 三轮都没点成（按钮始终被禁用），判定点击未生效")
                else:
                    print("❌ 三轮点击后续期按钮仍在，判定点击未生效")
                try:
                    sb.save_screenshot("renew_click_failed.png")
                    print("📸 已保存现场截图: renew_click_failed.png")
                except Exception as e:
                    print(f"⚠️ 截图失败: {e}")

            print("⏳ 等待新的过期时间...")

            # 续期确认：点击后 bot-hosting 服务端可能延迟刷新，原先只等 6 秒就读页面，
            # 经常误判为「结果未知」—— 官网其实已续成功，日志却报未成功。
            # 改为最多轮询 60 秒：每 10 秒重新加载一次账单页再读，读到新倒计时/新到期日才算确认。
            CONFIRM_TIMEOUT = 60
            CONFIRM_INTERVAL = 10

            sb.sleep(6)

            # 提取新的到期日期和倒计时
            new_page_text = sb.get_page_source()
            new_expiry = get_expiry_from_dom(sb) or extract_expiry_date(new_page_text)
            new_match = re.search(CD_RE, new_page_text)

            waited = 0
            while (not new_match) and (not new_expiry or new_expiry == current_expiry) and waited < CONFIRM_TIMEOUT:
                sb.sleep(CONFIRM_INTERVAL)
                waited += CONFIRM_INTERVAL
                print(f"   …已等 {waited} 秒未读到新的到期信息，刷新账单页确认")
                try:
                    # 用 refresh 而不是重新 open：等同用户按 F5，
                    # 且不会因站点路径迁移（/a → /dash）而撞 404。
                    sb.refresh()
                    sb.wait_for_ready_state_complete()
                    sb.sleep(2)
                    # refresh 后广告拦截弹窗可能又冒出来（挡住页面读取）
                    try:
                        dismiss_adblock_modal(sb)
                    except Exception:
                        pass
                except Exception as e:
                    print(f"   ⚠️ 刷新失败，改走直连账单页: {e}")
                    open_billings(sb)
                    try:
                        dismiss_adblock_modal(sb)
                    except Exception:
                        pass
                new_page_text = sb.get_page_source()
                new_expiry = get_expiry_from_dom(sb) or extract_expiry_date(new_page_text)
                new_match = re.search(CD_RE, new_page_text)

            if new_match:
                new_countdown = new_match.group(1)
                print(f"✅ 续期成功！新的倒计时: {new_countdown}")
                if new_expiry:
                    print(f"📅 新的到期日期: {new_expiry}")
                send_telegram_message(
                    format_notification(
                        "✅ 续期成功",
                        extra=f"⏱️ 可续期时间: {format_countdown(new_countdown)}后",
                        expiry_date=new_expiry or "（未获取到）"
                    )
                )
            else:
                # 判成功的两道关：① 日期真的变了 ② 新日期是「今天之后」的合理日期。
                # 2026-12-16 事故：页面里某个非日期数字串被读成 3925/10/26，
                # 与当前的 2026/12/15 「不一样」，于是被当成续期成功 —— 其实根本没续。
                # 加上「新日期必须晚于今天」这道校验，垃圾值再也没法冒充成功。
                new_is_future = False
                if new_expiry:
                    try:
                        y, mo, dd = (int(x) for x in new_expiry.split("/"))
                        new_dt = datetime(y, mo, dd).date()
                        # 同时要求年份合理（防 3925 这类垃圾值），且晚于今天
                        new_is_future = (_is_plausible_date(new_expiry)
                                         and new_dt > datetime.now().date())
                    except Exception:
                        new_is_future = False

                if new_expiry and current_expiry and new_expiry != current_expiry and new_is_future:
                    print(f"✅ 续期成功，到期日期已更新为: {new_expiry}")
                    send_telegram_message(
                        format_notification(
                            "✅ 续期成功",
                            extra="到期日期已更新",
                            expiry_date=new_expiry
                        )
                    )
                else:
                    print(f"⚠️ 续期结果未知，到期日期未确认更新（当前={current_expiry}，读到={new_expiry}），请手动检查")
                    send_telegram_message(
                        format_notification(
                            "⚠️ 续期可能未成功",
                            extra="请登录后台检查",
                            expiry_date=current_expiry or "（未获取到）"
                        )
                    )

        else:
            if countdown_text:
                friendly = format_countdown(countdown_text)
                if is_recently_renewed(countdown_text):
                    # 倒计时 23~24 小时 → 不到 1 小时前刚续期过（例如月末 31→1 边界连跑两天）
                    # 静默处理：不推送通知、不重复操作
                    print(f"✅ 前序已续期完成（倒计时 {countdown_text}），本次无需操作，不发通知")
                else:
                    print(f"⏳ 未到续期时间，倒计时: {countdown_text} ({friendly})")
                    send_telegram_message(
                        format_notification(
                            "⏳ 未到续期时间",
                            extra=f"⏱️ 可续期时间: {friendly}后",
                            expiry_date=current_expiry or "（未获取到）"
                        )
                    )
            else:
                print("ℹ️ 未找到续期按钮或倒计时，状态未知")
                # 诊断：把当前页面标题与可见按钮打出来 —— 若是「账单 | Bot-Hosting」
                # 中文界面，说明站点被切了中文（2026-12-24 时区设成 Asia/Shanghai 时发生）。
                try:
                    print(f"🔎 诊断: Title={sb.get_page_title()} | 当前URL={sb.get_current_url()}")
                    btns = js_eval(sb,
                        "return [...document.querySelectorAll('button')]"
                        ".filter(b => b.offsetParent !== null || b.getBoundingClientRect().width > 0)"
                        ".map(b => (b.textContent || '').trim()).filter(t => t).slice(0, 20);"
                    )
                    print(f"🔎 诊断: 可见按钮={btns}")
                except Exception as e:
                    print(f"⚠️ 诊断失败: {e}")
                send_telegram_message(
                    format_notification(
                        "ℹ️ 无需续期",
                        extra="当前状态未知，请手动检查",
                        expiry_date=current_expiry or "（未获取到）"
                    )
                )

        print("🏁 脚本执行完毕")

if __name__ == "__main__":
    main()
