"""
Synchronous Selenium-compatible wrapper around nodriver's async API.

Provides a drop-in replacement for selenium.webdriver.Chrome that uses
nodriver under the hood. This bypasses Cloudflare since nodriver uses
CDP directly without chromedriver.
"""

import asyncio
import time
from selenium.common.exceptions import (
    NoSuchElementException,
    TimeoutException,
    NoAlertPresentException,
)
from selenium.webdriver.common.by import By


def _by_to_css(by, value):
    """Convert a Selenium By locator to a CSS selector string."""
    if by == By.CSS_SELECTOR:
        return value
    elif by == By.ID:
        return f"#{value}"
    elif by == By.CLASS_NAME:
        return f".{value}"
    elif by == By.TAG_NAME:
        return value
    elif by == By.NAME:
        return f'[name="{value}"]'
    else:
        # By.XPATH — not natively supported, handle separately
        return None


class NodriverElement:
    """Wraps a nodriver element to provide Selenium WebElement interface."""

    def __init__(self, nd_elem, run_fn, tab):
        self._elem = nd_elem
        self._run = run_fn
        self._tab = tab

    @property
    def text(self):
        return self._elem.text or ""

    @property
    def tag_name(self):
        return (self._elem.tag_name or "").lower()

    def click(self):
        self._run(self._elem.click())

    def send_keys(self, text):
        self._run(self._elem.send_keys(text))

    def clear(self):
        self._run(self._elem.clear_input())

    def get_attribute(self, name):
        # Mimic Selenium's get_attribute: returns JS property if HTML attribute is absent.
        try:
            result = self._run(self._elem.apply(
                f'(el) => {{ var v = el.getAttribute("{name}"); '
                f'return v !== null ? v : (typeof el["{name}"] !== "undefined" ? String(el["{name}"]) : null); }}'
            ))
            if result is not None:
                return result
        except Exception as e:
            import logging
            logging.getLogger(__name__).debug(f"get_attribute apply failed for '{name}': {e}")
        # Fall back to attrs dict
        val = self._elem.attrs.get(name)
        if val is not None:
            return val
        return None

    def get_dom_attribute(self, name):
        """Selenium 4 compatibility — same as get_attribute for DOM attributes."""
        return self.get_attribute(name)

    def get_property(self, name):
        """Get a JS property of the element."""
        try:
            return self._run(self._elem.apply(f'(el) => el["{name}"]'))
        except Exception:
            return None

    def is_displayed(self):
        try:
            result = self._run(self._elem.apply(
                '(el) => { var s = window.getComputedStyle(el); '
                'return s.display !== "none" && s.visibility !== "hidden" && s.opacity !== "0"; }'
            ))
            return bool(result)
        except Exception:
            return True

    def is_enabled(self):
        try:
            result = self._run(self._elem.apply('(el) => !el.disabled'))
            return bool(result)
        except Exception:
            return True

    def is_selected(self):
        try:
            result = self._run(self._elem.apply('(el) => el.selected'))
            return bool(result)
        except Exception:
            return False

    def find_element(self, by, value):
        css = _by_to_css(by, value)
        if css is None and by == By.XPATH:
            return self._find_by_xpath(value)
        try:
            result = self._run(self._tab.select(css, timeout=2))
            if result is None:
                raise NoSuchElementException(f"No element found: {by}={value}")
            return NodriverElement(result, self._run, self._tab)
        except Exception as e:
            if "NoSuchElement" in type(e).__name__:
                raise
            raise NoSuchElementException(f"No element found: {by}={value}")

    def find_elements(self, by, value):
        css = _by_to_css(by, value)
        if css is None and by == By.XPATH:
            return self._find_elements_by_xpath(value)
        try:
            results = self._run(self._tab.select_all(css))
            return [NodriverElement(r, self._run, self._tab) for r in (results or [])]
        except Exception:
            return []

    def _find_by_xpath(self, xpath):
        """Handle relative XPath (../../.. etc) via JS."""
        # Count parent traversals
        if xpath.replace("/", "").replace(".", "") == "":
            levels = xpath.count("..")
            js = f"""
                (function() {{
                    let el = arguments[0];
                    for (let i = 0; i < {levels}; i++) el = el.parentElement;
                    return el;
                }})(document.querySelector('[data-nd-tag]'))
            """
            # For ancestor navigation, use JS from the tab
            try:
                result = self._run(self._tab.evaluate(
                    f'(function(){{ let e = document.querySelector("*"); '
                    f'for(let i=0;i<{levels};i++) e=e.parentElement; return e; }})()'
                ))
                return NodriverElement(result, self._run, self._tab) if result else None
            except Exception:
                raise NoSuchElementException(f"XPath not supported: {xpath}")
        raise NoSuchElementException(f"XPath not supported: {xpath}")

    def _find_elements_by_xpath(self, xpath):
        raise NoSuchElementException(f"XPath not supported in wrapper: {xpath}")


class _AlertProxy:
    """Minimal alert proxy for dismiss_alert compatibility."""

    def __init__(self, text=""):
        self.text = text

    def accept(self):
        pass

    def dismiss(self):
        pass


class _SwitchTo:
    """Minimal switch_to proxy."""

    def __init__(self, wrapper):
        self._wrapper = wrapper

    @property
    def alert(self):
        if self._wrapper._last_alert_text is not None:
            text = self._wrapper._last_alert_text
            self._wrapper._last_alert_text = None
            return _AlertProxy(text)
        raise NoAlertPresentException("No alert present")


class NodriverWrapper:
    """
    Synchronous Selenium WebDriver-compatible wrapper around a nodriver Browser.

    Provides the same interface as selenium.webdriver.Chrome so existing
    bot code can use it without modification.
    """

    def __init__(self, nd_browser, nd_loop):
        self._browser = nd_browser
        self._loop = nd_loop
        self._tab = None
        self._last_alert_text = None
        self.switch_to = _SwitchTo(self)

        # Set up auto-dismiss for JS dialogs
        self._setup_dialog_handler()

    def _run(self, coro):
        """Run an async coroutine on the nodriver event loop synchronously."""
        import inspect
        if not inspect.isawaitable(coro):
            # Not a coroutine — return directly (already resolved)
            return coro
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result(timeout=60)

    def _setup_dialog_handler(self):
        """Auto-accept JavaScript alerts/confirms/prompts."""
        try:
            from nodriver import cdp

            async def _handle_dialog(event):
                self._last_alert_text = event.message
                tab = self._browser.main_tab
                await tab.send(cdp.page.handle_java_script_dialog(accept=True))

            tab = self._browser.main_tab
            if tab:
                tab.add_handler(cdp.page.JavascriptDialogOpening, _handle_dialog)
        except Exception:
            pass

    def _ensure_tab(self):
        if self._tab is None:
            self._tab = self._browser.main_tab

    def get(self, url):
        self._ensure_tab()
        # Navigate within the same tab (preserves session/cookies)
        self._run(self._tab.get(url))
        # Update tab reference in case browser.get returned a new one
        self._tab = self._browser.main_tab

    @property
    def current_url(self):
        self._ensure_tab()
        try:
            return self._run(self._tab.evaluate("window.location.href"))
        except Exception:
            return ""

    @property
    def page_source(self):
        self._ensure_tab()
        try:
            return self._run(self._tab.evaluate(
                "document.documentElement.outerHTML"
            ))
        except Exception:
            return ""

    @property
    def title(self):
        self._ensure_tab()
        try:
            return self._run(self._tab.evaluate("document.title"))
        except Exception:
            return ""

    def find_element(self, by, value):
        self._ensure_tab()
        css = _by_to_css(by, value)
        if css is None:
            raise NoSuchElementException(f"Unsupported locator: {by}={value}")
        try:
            elem = self._run(self._tab.select(css, timeout=5))
            if elem is None:
                raise NoSuchElementException(f"No element: {by}={value}")
            return NodriverElement(elem, self._run, self._tab)
        except NoSuchElementException:
            raise
        except Exception:
            raise NoSuchElementException(f"No element: {by}={value}")

    def find_elements(self, by, value):
        self._ensure_tab()
        css = _by_to_css(by, value)
        if css is None:
            return []
        try:
            elems = self._run(self._tab.select_all(css))
            return [NodriverElement(e, self._run, self._tab) for e in (elems or [])]
        except Exception:
            return []

    def set_window_size(self, width, height):
        """Best-effort window resize via CDP."""
        try:
            from nodriver import cdp
            self._run(
                self._browser.main_tab.send(
                    cdp.browser.set_window_bounds(
                        self._browser.main_tab.browser_context_id
                        if hasattr(self._browser.main_tab, "browser_context_id")
                        else 0,
                        cdp.browser.Bounds(width=width, height=height),
                    )
                )
            )
        except Exception:
            pass

    def save_screenshot(self, path):
        self._ensure_tab()
        try:
            self._run(self._tab.save_screenshot(path))
        except Exception:
            pass

    def execute_script(self, script, *args):
        """Execute JavaScript on the page."""
        self._ensure_tab()
        try:
            from nodriver import cdp
            result = self._run(self._tab.evaluate(script))
            # evaluate() returns ExceptionDetails on JS errors
            if isinstance(result, cdp.runtime.ExceptionDetails):
                return None
            # evaluate() may return a RemoteObject when value is null
            if isinstance(result, cdp.runtime.RemoteObject):
                return None
            return result
        except Exception:
            return None

    def execute_cdp_cmd(self, cmd, params):
        """No-op for compatibility."""
        pass

    def close(self):
        pass

    def quit(self):
        try:
            self._browser.stop()
        except Exception:
            pass

    def add_cookie(self, cookie_dict):
        """No-op — cookies managed by nodriver's Chrome."""
        pass
