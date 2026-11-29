"""pywebview asosidagi oddiy brauzer avtomatlashtirish.

pywebview'ning GUI sikli asosiy oqimda ishlashi shart (`webview.start()` bloklaydi),
shuning uchun foydalanuvchi skripti alohida oqimda bajariladi. Qarang: `run()`.
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit

import webview
from webview.errors import JavascriptException

SESSION_DIR = Path.cwd() / ".session"
ALLOWED_SCHEMES = {"http", "https"}
BLANK_PAGE = "<!doctype html><title></title>"
START_TIMEOUT = 20.0

# Har bir JS chaqiruvida `H` nomi bilan mavjud yordamchilar.
#   H.find(t)  — elementlar ro'yxati; `t` uchtadan biri: {ref: N} (outline / search / elements raqami),
#                {text: "..."} (ko'rinadigan matn, katta-kichik harf farqsiz) yoki {css: "..."}.
#   H.ref(el)  — elementga doimiy raqam beradi (`data-mcp-ref` atributi).
HELPERS = """(() => {
    const SKIP = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE']);
    const clean = s => String(s || '').replace(/\\s+/g, ' ').trim();
    const label = el => clean(el.innerText || el.placeholder || el.getAttribute('aria-label')
        || (el.type === 'submit' || el.type === 'button' ? el.value : ''));
    const visible = el => el.getClientRects().length > 0;
    const ref = el => el.dataset.mcpRef
        || (el.dataset.mcpRef = String(window.__mcpRef = (window.__mcpRef || 0) + 1));
    const attr = (el, name) => typeof el[name] === 'string' ? el[name] : el.getAttribute(name);
    const byText = query => {
        const needle = query.trim().toLowerCase();
        const has = el => !SKIP.has(el.tagName) && label(el).toLowerCase().includes(needle);
        // Eng ichki element olinadi: <body> emas, aynan matn turgan <button>.
        const hits = Array.from(document.querySelectorAll('body *'))
            .filter(el => has(el) && !Array.from(el.children).some(has));
        const shown = hits.filter(visible);
        return shown.length ? shown : hits;
    };
    const find = t => t.ref != null ? Array.from(document.querySelectorAll(`[data-mcp-ref="${t.ref}"]`))
        : t.text != null ? byText(t.text)
        : Array.from(document.querySelectorAll(t.css));
    return {clean, label, visible, ref, attr, byText, find};
})()"""

# Sahifa "tinchlanganini" aniqlash uchun: DOM o'zgarishlari va tarmoq so'rovlarini kuzatadi va
# oxirgi faollikdan beri necha ms o'tganini qaytaradi (ochiq fetch/XHR so'rovi bo'lsa — 0).
IDLE_JS = """(() => {
    const w = window;
    if (!w.__mcpIdle) {
        let last = performance.now(), pending = 0;
        const touch = () => { last = performance.now(); };
        new MutationObserver(touch).observe(document, {childList: true, subtree: true, characterData: true});
        try { new PerformanceObserver(touch).observe({type: 'resource'}); } catch (e) {}
        const fetch0 = w.fetch;
        if (fetch0) w.fetch = (...args) => {
            pending++; touch();
            return fetch0.apply(w, args).finally(() => { pending--; touch(); });
        };
        const send0 = XMLHttpRequest.prototype.send;
        XMLHttpRequest.prototype.send = function (...args) {
            pending++; touch();
            this.addEventListener('loadend', () => { pending--; touch(); }, {once: true});
            return send0.apply(this, args);
        };
        w.__mcpIdle = () => pending > 0 ? 0 : performance.now() - last;
    }
    return w.__mcpIdle();
})()"""
SETTLE_QUIET = 0.5    # shuncha soniya hech narsa o'zgarmasa — sahifa tayyor
SETTLE_TIMEOUT = 5.0  # doim o'zgarib turadigan sahifalarda ham bundan ko'p kutilmaydi

INTERACTIVE = (
    "a[href], button, input:not([type=hidden]), textarea, select, summary, [onclick], "
    "[role=button], [role=link], [role=checkbox], [role=tab], [role=menuitem], [contenteditable=''], "
    "[contenteditable=true]"
)
OUTLINE = "h1, h2, h3, h4, header, nav, main, aside, footer, section, article, form, table, dialog"
KEY_CODES = {
    "Enter": 13, "Escape": 27, "Tab": 9, "Backspace": 8, " ": 32,
    "ArrowLeft": 37, "ArrowUp": 38, "ArrowRight": 39, "ArrowDown": 40,
}


# Elementni ko'rsatish: satr — CSS selektor; lug'at — {"ref": 4}, {"text": "Login"} yoki {"css": "#id"}.
Target = str | dict[str, Any]


def _target(target: Target) -> dict[str, Any]:
    """Target'ni tekshiradi va JS uchun aniq bitta kalitli obyektga aylantiradi."""
    if isinstance(target, str):
        return {"css": target}
    given = {k: v for k, v in target.items() if v is not None}
    if len(given) != 1 or not given.keys() <= {"ref", "text", "css"}:
        raise ValueError("Give exactly one of: ref, text, selector")
    if "ref" in given and (isinstance(given["ref"], bool) or not isinstance(given["ref"], int)):
        raise ValueError(f"ref butun son bo'lishi kerak: {given['ref']!r}")
    return given


def _describe(target: Target) -> str:
    """Xato xabarlari uchun: `ref=4`, `text="Login"` yoki CSS selektorning o'zi."""
    (kind, value), = _target(target).items()
    return {"ref": f"ref={value}", "text": f'text="{value}"', "css": value}[kind]


def _same_document(a: str, b: str) -> bool:
    """Ikki manzil bitta hujjatmi (`#...` qismi va bo'sh yo'l o'rnidagi `/` hisobga olinmaydi)."""
    def key(url: str) -> tuple[str, ...]:
        parts = urlsplit(url)
        return parts.scheme, parts.netloc.lower(), parts.path or "/", parts.query
    return key(a) == key(b)


def _tidy(text: str) -> str:
    """Bo'sh joylarni ixchamlaydi, qatorlarni saqlaydi; jadval ustunlari ` | ` bilan ajraladi."""
    text = re.sub(r"[ \xa0]+", " ", text.replace("\t", " | "))
    text = "\n".join(line.strip() for line in text.splitlines())
    return re.sub(r"\n{3,}", "\n\n", text).strip()


class BrowserError(Exception):
    """Barcha brauzer xatolarining umumiy asosi."""


class NavigationError(BrowserError):
    """Sahifa ochilmadi (tarmoq xatosi, noto'g'ri manzil va h.k.)."""


class ElementNotFound(BrowserError, LookupError):
    """CSS selektor bo'yicha element topilmadi."""


class BrowserTimeout(BrowserError, TimeoutError):
    """Kutilgan voqea belgilangan vaqtda sodir bo'lmadi."""


@dataclass(frozen=True)
class Page:
    url: str
    title: str


class Browser:
    """pywebview oynasini boshqaradigan qulay interfeys."""

    def __init__(self, window: webview.Window, loaded: threading.Event) -> None:
        self._window = window
        self._loaded = loaded

    # ------------------------------------------------------------------ ichki

    def js(self, script: str) -> Any:
        """Sahifada JavaScript bajaradi va natijani qaytaradi."""
        try:
            return self._window.evaluate_js(script)
        except JavascriptException as exc:
            # pywebview xatoni {name, stack} ko'rinishida beradi — faqat birinchi qator kerak.
            detail = exc.args[0] if exc.args else exc
            if isinstance(detail, dict):
                detail = (detail.get("stack") or detail.get("message") or detail.get("name") or "").splitlines()[0]
            raise BrowserError(f"JavaScript xatosi: {detail}") from exc

    def _call(self, fn: str, *args: Any) -> Any:
        """JS funksiyasini argumentlar bilan chaqiradi (argumentlar JSON bo'lib xavfsiz uzatiladi).
        Funksiya ichida `H` yordamchilari mavjud (qarang: HELPERS)."""
        return self.js(f"((H) => ({fn})(...{json.dumps(args)}))({HELPERS})")

    def _on(self, selector: Target, fn: str, *args: Any) -> Any:
        """`fn(element, *args)` ni elementda ishlatadi; element yo'q bo'lsa ElementNotFound."""
        result = self._call(
            "(sel, ...args) => {"
            "  const el = H.find(sel)[0];"
            f"  return el ? [({fn})(el, ...args)] : null;"
            "}",
            _target(selector),
            *args,
        )
        if result is None:
            raise ElementNotFound(f"Topilmadi: {_describe(selector)}")
        return result[0]

    @contextmanager
    def _navigation(self, timeout: float) -> Iterator[None]:
        """Ichidagi amal sahifa yuklanishiga olib kelsa, yuklanishni va JS chizib bo'lishini kutadi."""
        self._loaded.clear()
        yield
        if not self._loaded.wait(timeout):
            raise BrowserTimeout(f"Sahifa {timeout:g}s ichida yuklanmadi")
        self.settle()

    def settle(self, quiet: float = SETTLE_QUIET, timeout: float = SETTLE_TIMEOUT) -> None:
        """Sahifa tinchlanguncha kutadi: DOM va tarmoq `quiet` soniya jim tursa yoki `timeout` o'tsa."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with suppress(BrowserError):
                if (self.js(IDLE_JS) or 0) >= quiet * 1000:
                    return
            time.sleep(0.1)

    # ---------------------------------------------------------------- sahifa

    @property
    def url(self) -> str:
        return self.js("location.href") or ""

    @property
    def title(self) -> str:
        return self.js("document.title") or ""

    @property
    def text(self) -> str:
        return _tidy(self.js("document.body ? document.body.innerText : ''") or "")

    @property
    def html(self) -> str:
        return re.sub(r' data-mcp-ref="\d+"', "", self.js("document.documentElement.outerHTML") or "")

    def links(self) -> list[dict[str, str]]:
        """http(s) havolalar, takrorlanmasdan (bir xil manzildan matnlisi olinadi)."""
        found = self._call(
            "() => Array.from(document.links, a => ({text: H.clean(a.innerText), href: a.href}))"
        ) or []
        unique: dict[str, dict[str, str]] = {}
        for link in found:
            if urlsplit(link["href"]).scheme in ALLOWED_SCHEMES and not unique.get(link["href"], {}).get("text"):
                unique[link["href"]] = link
        return list(unique.values())

    # -------------------------------------------------------- sahifani o'rganish
    # Bu metodlar topgan elementlarga `ref` beradi — keyin selektor o'rniga {"ref": N} ishlatiladi.

    def outline(self, limit: int = 60) -> list[dict[str, Any]]:
        """Sahifa xaritasi: sarlavhalar, bo'limlar, formalar, jadvallar (ichma-ichligi `depth` da)."""
        return self._call(
            r"""(sel, limit) => Array.from(document.querySelectorAll(sel)).filter(H.visible)
                .slice(0, limit).map(el => {
                    let depth = 0;
                    for (let p = el.parentElement; p; p = p.parentElement) if (p.matches(sel)) depth++;
                    const tag = el.tagName.toLowerCase();
                    const isHeading = /^h\d$/.test(tag);
                    const heading = isHeading ? el : el.querySelector('h1, h2, h3, h4, h5, h6, legend, caption');
                    const name = H.clean(heading ? heading.innerText : el.getAttribute('aria-label') || el.id);
                    const info = tag === 'form'
                        ? el.querySelectorAll('input:not([type=hidden]), textarea, select').length + ' fields'
                        : tag === 'table' ? el.rows.length + ' rows'
                        : tag === 'nav' ? el.querySelectorAll('a').length + ' links'
                        : isHeading ? '' : H.clean(el.innerText).length + ' chars';
                    return {ref: H.ref(el), depth, tag, name: name.slice(0, 60), info};
                })""",
            OUTLINE,
            limit,
        ) or []

    def find_text(self, query: str, limit: int = 10, context: int = 80) -> list[dict[str, str]]:
        """Matnni qidiradi: har bir topilgan joy uchun `ref` va atrofidagi qisqa parcha."""
        return self._call(
            """(query, limit, context) => H.byText(query).slice(0, limit).map(el => {
                const block = el.closest('p, li, tr, dd, dt, h1, h2, h3, h4, h5, h6, blockquote, pre, label')
                    || el.parentElement || el;
                const text = H.clean(block.innerText);
                const at = Math.max(0, text.toLowerCase().indexOf(query.trim().toLowerCase()));
                const start = Math.max(0, at - context);
                const end = at + query.length + context;
                return {
                    ref: H.ref(el),
                    tag: el.tagName.toLowerCase(),
                    snippet: (start > 0 ? '…' : '') + text.slice(start, end) + (end < text.length ? '…' : ''),
                };
            })""",
            query,
            limit,
            context,
        ) or []

    def elements(self, limit: int = 60) -> list[dict[str, Any]]:
        """Ko'rinib turgan bosiladigan va to'ldiriladigan elementlar."""
        return self._call(
            """(sel, limit) => Array.from(document.querySelectorAll(sel)).filter(H.visible)
                .slice(0, limit).map(el => {
                    const field = ['INPUT', 'TEXTAREA', 'SELECT'].includes(el.tagName) && el.type !== 'password';
                    return {
                        ref: H.ref(el),
                        tag: el.tagName.toLowerCase(),
                        type: el.tagName === 'INPUT' ? el.type : '',
                        text: (H.label(el) || el.name || el.title || '').slice(0, 80),
                        value: field ? H.clean(el.value).slice(0, 40) : '',
                        checked: !!el.checked,
                        href: el.getAttribute('href') || '',
                    };
                })""",
            INTERACTIVE,
            limit,
        ) or []

    # ------------------------------------------------------------ navigatsiya

    def open(self, url: str, *, wait_for: str | None = None, timeout: float = 30.0) -> Page:
        """Manzilni ochadi. `wait_for` — sahifada paydo bo'lishi kutiladigan CSS selektor."""
        if "://" not in url:
            url = "https://" + url
        if urlsplit(url).scheme not in ALLOWED_SCHEMES:
            raise ValueError("Faqat http:// va https:// ruxsat etiladi")

        # O'sha hujjatga load_url qilinsa sahifa yuklanmaydi va pywebview osilib qoladi (qarang: reload).
        here = self.url
        if not _same_document(here, url):
            with self._navigation(timeout):
                self._window.load_url(url)
        elif urlsplit(url).fragment != urlsplit(here).fragment:
            self._call("(hash) => { location.hash = hash; }", urlsplit(url).fragment)
        # Yuklanish xatosida brauzer xato sahifasini ochadi (http/https emas).
        current = self.url
        if urlsplit(current).scheme not in ALLOWED_SCHEMES:
            raise NavigationError(f"Sahifa ochilmadi: {url} (hozir: {current})")

        if wait_for:
            self.wait_for(wait_for, timeout)
        return Page(current, self.title)
    

    def back(self, timeout: float = 10.0) -> None:
        with self._navigation(timeout):
            self.js("history.back()")

    def forward(self, timeout: float = 10.0) -> None:
        with self._navigation(timeout):
            self.js("history.forward()")

    def reload(self, timeout: float = 30.0) -> None:
        # load_url(o'sha URL) sahifani yangilamaydi va pywebview'ning `loaded` hodisasini
        # o'chirib qo'yadi — keyingi barcha JS chaqiruvlar osilib qoladi.
        with self._navigation(timeout):
            self.js("location.reload()")

    # --------------------------------------------------------------- elementlar

    def exists(self, selector: Target) -> bool:
        return bool(self._call("(sel) => H.find(sel).length > 0", _target(selector)))

    def wait_for(self, selector: Target, timeout: float = 10.0, interval: float = 0.2) -> None:
        _target(selector)  # noto'g'ri target bo'lsa kutmasdan darhol xato
        deadline = time.monotonic() + timeout
        while True:
            # Sahifa almashayotganda JS vaqtincha ishlamasligi mumkin — keyingi urinishda qayta tekshiramiz.
            with suppress(Exception):
                if self.exists(selector):
                    return
            if time.monotonic() >= deadline:
                raise BrowserTimeout(f"Element chiqmadi: {_describe(selector)}")
            time.sleep(interval)

    def get_text(self, selector: Target) -> str:
        return _tidy(self._on(selector, "el => el.innerText || el.textContent || ''"))

    def get_html(self, selector: Target) -> str:
        html = re.sub(r' data-mcp-ref="\d+"', "", self._on(selector, "el => el.innerHTML"))
        return re.sub(r'\s+', ' ', html).strip()

    def get_attr(self, selector: Target, name: str) -> str | None:
        """Atribut qiymati; `href`, `src`, `value` kabilar uchun to'liq / joriy qiymat qaytadi."""
        return self._on(selector, "(el, name) => H.attr(el, name)", name)

    def get_all(self, selector: Target, attribute: str | None = None, limit: int = 50) -> list[str]:
        """Selektorga mos barcha elementlarning matni (yoki `attribute` qiymati); bo'shlari tashlanadi."""
        return self._call(
            """(sel, name, limit) => H.find(sel)
                .map(el => name ? H.attr(el, name) : H.clean(el.innerText || el.textContent))
                .filter(v => v).slice(0, limit)""",
            _target(selector),
            attribute,
            limit,
        ) or []

    # ------------------------------------------------------------------ amallar

    def click(self, selector: Target, *, navigates: bool = False, timeout: float = 30.0) -> None:
        """Elementni bosadi. Bosish yangi sahifaga olib borsa `navigates=True` bering."""
        with self._navigation(timeout) if navigates else nullcontext():
            self._on(selector, "el => { el.scrollIntoView({block: 'center'}); el.click(); }")

    def type(self, selector: Target, text: str, *, clear: bool = True) -> None:
        # Qiymat native setter orqali beriladi — React/Vue kabi freymvorklar o'zgarishni ko'radi.
        self._on(
            selector,
            """(el, text, clear) => {
                el.focus();
                if (el.isContentEditable) {
                    el.textContent = (clear ? '' : el.textContent) + text;
                    el.dispatchEvent(new Event('input', {bubbles: true}));
                    return;
                }
                const proto = el instanceof HTMLTextAreaElement
                    ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
                const setValue = Object.getOwnPropertyDescriptor(proto, 'value').set;
                setValue.call(el, (clear ? '' : el.value) + text);
                el.dispatchEvent(new Event('input', {bubbles: true}));
                el.dispatchEvent(new Event('change', {bubbles: true}));
            }""",
            text,
            clear,
        )

    def submit(self, selector: Target, *, navigates: bool = False, timeout: float = 30.0) -> None:
        """Forma (yoki forma ichidagi element) ni yuboradi."""
        with self._navigation(timeout) if navigates else nullcontext():
            in_form = self._on(
                selector,
                """el => {
                    const form = el.tagName === 'FORM' ? el : el.form || el.closest('form');
                    if (!form) return false;
                    form.requestSubmit ? form.requestSubmit() : form.submit();
                    return true;
                }""",
            )
        if not in_form:
            raise ValueError(f"Element formaga tegishli emas: {_describe(selector)}")

    def select(self, selector: Target, choice: str) -> str:
        """<select> dan variant tanlaydi (qiymati yoki ko'rinadigan matni bo'yicha); tanlangan matnni qaytaradi."""
        result = self._on(
            selector,
            """(el, choice) => {
                if (el.tagName !== 'SELECT') return {error: true};
                const options = Array.from(el.options);
                const want = choice.trim().toLowerCase();
                const opt = options.find(o => o.value === choice || H.clean(o.text).toLowerCase() === want)
                    || options.find(o => H.clean(o.text).toLowerCase().includes(want));
                if (!opt) return {options: options.slice(0, 30).map(o => H.clean(o.text))};
                el.value = opt.value;
                el.dispatchEvent(new Event('input', {bubbles: true}));
                el.dispatchEvent(new Event('change', {bubbles: true}));
                return {selected: H.clean(opt.text)};
            }""",
            choice,
        )
        if result.get("error"):
            raise ValueError(f"Element <select> emas: {_describe(selector)}")
        if "options" in result:
            raise ValueError(f"Variant topilmadi: {choice}. Mavjudlari: {', '.join(result['options'])}")
        return result["selected"]

    def press(self, key: str, selector: Target | None = None, *, navigates: bool = False, timeout: float = 30.0) -> None:
        """Klavish bosadi (Enter, Escape, Tab, ArrowDown...). `selector` berilmasa — fokusdagi elementga."""
        with self._navigation(timeout) if navigates else nullcontext():
            found = self._call(
                """(sel, key, code) => {
                    const el = sel ? H.find(sel)[0] : (document.activeElement || document.body);
                    if (!el) return false;
                    if (sel) el.focus();
                    const fire = type => {
                        const ev = new KeyboardEvent(type, {key, code: key, bubbles: true, cancelable: true});
                        // Eski saytlar e.keyCode ni tekshiradi, konstruktor esa uni bermaydi.
                        Object.defineProperty(ev, 'keyCode', {get: () => code});
                        Object.defineProperty(ev, 'which', {get: () => code});
                        return el.dispatchEvent(ev);
                    };
                    const allowed = fire('keydown');
                    fire('keypress');
                    fire('keyup');
                    // Sun'iy hodisa brauzerning o'z amalini bajarmaydi — Enter'da formani o'zimiz yuboramiz.
                    if (allowed && key === 'Enter' && el.form && el.tagName !== 'TEXTAREA') {
                        el.form.requestSubmit ? el.form.requestSubmit() : el.form.submit();
                    }
                    return true;
                }""",
                None if selector is None else _target(selector),
                key,
                KEY_CODES.get(key, 0),
            )
            if not found:
                raise ElementNotFound(f"Topilmadi: {_describe(selector)}")

    def scroll(self, direction: str = "down") -> dict[str, int]:
        """Sahifani aylantiradi: down / up (bir ekran), top / bottom. Yangi holatni qaytaradi."""
        moves = {
            "down": "window.scrollBy({top: innerHeight * 0.9, behavior: 'instant'})",
            "up": "window.scrollBy({top: -innerHeight * 0.9, behavior: 'instant'})",
            "top": "window.scrollTo({top: 0, behavior: 'instant'})",
            "bottom": "window.scrollTo({top: document.body.scrollHeight, behavior: 'instant'})",
        }
        if direction not in moves:
            raise ValueError(f"direction quyidagilardan biri bo'lishi kerak: {', '.join(moves)}")
        return self.js(
            f"{moves[direction]}; "
            "({y: Math.round(scrollY), height: document.documentElement.scrollHeight, view: innerHeight})"
        )

    def scroll_bottom(self) -> None:
        self.scroll("bottom")


def run(task: Callable[[Browser], Any],*,show: bool = False,session: bool = False,debug: bool = False) -> Any:
    """Oynani ochadi va `task(browser)` ni alohida oqimda bajaradi.

    show          — oynani ko'rsatish (standart: yashirin).
    session       — cookie va seansni SESSION_DIR (`./.browser`) da saqlash (standart: saqlanmaydi).

    `task` natijasini qaytaradi; `task` xato bergan bo'lsa, xatoni shu yerda qayta ko'taradi.
    """
    window = webview.create_window("Browser", html=BLANK_PAGE, width=700, height=620, hidden=not show)
    loaded = threading.Event()
    window.events.loaded += loaded.set

    outcome: dict[str, Any] = {}

    def worker() -> None:
        try:
            if not loaded.wait(START_TIMEOUT):
                raise BrowserTimeout("Boshlang'ich sahifa yuklanmadi")
            outcome["result"] = task(Browser(window, loaded))
        except Exception as exc:  # asosiy oqimda qayta ko'tariladi
            outcome["error"] = exc
        finally:
            with suppress(Exception):  # foydalanuvchi oynani o'zi yopgan bo'lishi mumkin
                window.destroy()

    options: dict[str, Any] = {"debug": debug, "private_mode": not session}
    if session:
        SESSION_DIR.mkdir(parents=True, exist_ok=True)
        options["storage_path"] = str(SESSION_DIR)
    if sys.platform == "win32":
        options["gui"] = "edgechromium"

    # daemon=True: oyna qo'lda yopilsa, osilib qolgan skript dasturni to'xtatib turmaydi.
    threading.Thread(target=worker, daemon=True).start()
    webview.start(**options)

    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("result")