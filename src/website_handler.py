import datetime
import os
import re
import sys
import time
from typing import Dict, Union

import undetected_chromedriver as uc
from selenium import webdriver
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.common.by import By
from selenium.webdriver.firefox.service import Service as FirefoxService
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import Select, WebDriverWait

from abstracts.cdc_abstract import CDCAbstract, Types
from src.utils.common import selenium_common


def convert_to_datetime(date_str: str, time_str: str = None):
    if time_str:
        time_str = time_str.split(' ')[0]
        return datetime.datetime.strptime(f'{date_str} | {time_str}', '%d/%b/%Y | %H:%M')
    else:
        return datetime.datetime.strptime(date_str, "%d/%b/%Y")


class handler(CDCAbstract):
    def __init__(self, login_credentials, captcha_solver, log, notification_manager, browser_config, program_config):
        browser_type = browser_config["type"] or "firefox"
        headless = browser_config["headless_mode"] or False

        if browser_type.lower() != "firefox" and browser_type.lower() != "chrome":
            log.error("Invalid browser_type was given!")
            raise Exception("Invalid BROWSER_TYPE")

        self.home_url = "https://www.cdc.com.sg"
        self.booking_url = "https://bookingportal.cdc.com.sg"
        self.port = ""  # populated after login if the URL contains a port

        self.captcha_solver = captcha_solver
        self.log = log
        self.notification_manager = notification_manager

        self.browser_config = browser_config
        self.program_config = program_config

        self.auto_reserve = program_config["auto_reserve"]
        self.auto_restart = program_config["auto_restart"]
        self.reserve_for_same_day = program_config["reserve_for_same_day"]

        self.username = login_credentials["username"]
        self.password = login_credentials["password"]
        self.logged_in = False
        self.notification_update_msg = ""
        self.has_slots_reserved = False

        self.platform = "linux" if "linux" in sys.platform else "windows" if "win32" in sys.platform else "osx"

        self.opening_booking_page_callback_map = {
            Types.BTT: self.open_theory_test_booking_page,
            Types.RTT: self.open_theory_test_booking_page,
            Types.FTT: self.open_theory_test_booking_page,
            Types.PRACTICAL: self.open_practical_lessons_booking_page,
            Types.SIMULATOR: self.open_simulator_lessons_booking_page,
            Types.PT: self.open_practical_test_booking_page,
        }

        options = browser_type.lower() == "firefox" and webdriver.FirefoxOptions() or webdriver.ChromeOptions()
        if headless:
            options.add_argument("--headless")
        options.add_argument("--no-sandbox")
        options.add_argument("--no-proxy-server")

        driver_name = "geckodriver" if browser_type.lower() == "firefox" else "chromedriver"
        if self.platform == "windows":
            driver_name += ".exe"
        executable_path = os.path.join("drivers", self.platform, driver_name)

        remote_debugging = browser_config.get("remote_debugging", False)
        remote_port = browser_config.get("remote_debugging_port", 9222)
        manual_login = browser_config.get("manual_login", False)

        if manual_login and browser_type.lower() == "chrome":
            # Use nodriver (CDP-direct, no chromedriver) to launch Chrome.
            # This bypasses Cloudflare since there's no chromedriver binary.
            import asyncio
            import threading
            import nodriver as nd
            from src.utils.nodriver_wrapper import NodriverWrapper

            log.info("Launching browser via nodriver (Cloudflare bypass)...")

            # Persistent profile keeps Cloudflare cookies between runs
            profile_dir = os.path.join(os.path.abspath("temp"), "chrome_profile")
            os.makedirs(profile_dir, exist_ok=True)

            # Run nodriver in a background thread with a persistent event loop
            self._nd_loop = asyncio.new_event_loop()
            self._nd_browser = None

            def _start_nodriver():
                asyncio.set_event_loop(self._nd_loop)
                self._nd_browser = self._nd_loop.run_until_complete(
                    nd.start(
                        headless=headless,
                        user_data_dir=profile_dir,
                        browser_args=[
                            "--disable-blink-features=AutomationControlled",
                            "--no-first-run",
                            "--no-default-browser-check",
                        ],
                    )
                )
                self._nd_loop.run_forever()

            self._nd_thread = threading.Thread(target=_start_nodriver, daemon=True)
            self._nd_thread.start()

            # Wait for nodriver to be ready
            for _ in range(100):
                if self._nd_browser is not None:
                    break
                time.sleep(0.1)
            else:
                raise Exception("nodriver failed to start")

            log.info(f"nodriver Chrome started on port {self._nd_browser.config.port}")

            # Use Selenium-compatible wrapper around nodriver
            self.driver = NodriverWrapper(self._nd_browser, self._nd_loop)
        elif remote_debugging and browser_type.lower() == "chrome":
            # Connect to an existing Chrome instance launched by the user.
            log.info(f"Connecting to existing Chrome on port {remote_port}...")
            chrome_options = webdriver.ChromeOptions()
            chrome_options.debugger_address = f"127.0.0.1:{remote_port}"
            self.driver = webdriver.Chrome(options=chrome_options)
        elif browser_type.lower() == "firefox":
            self.driver = webdriver.Firefox(service=FirefoxService(executable_path=executable_path), options=options)
        else:
            # Use undetected-chromedriver to bypass bot-detection (hCaptcha, Cloudflare, etc.)
            uc_options = uc.ChromeOptions()
            uc_options.add_argument("--no-sandbox")
            uc_options.add_argument("--no-proxy-server")
            uc_options.add_argument("--disable-blink-features=AutomationControlled")
            uc_options.add_argument("--window-size=1600,768")
            self.driver = uc.Chrome(
                options=uc_options,
                headless=headless,
                use_subprocess=True,
            )
            # CDP: inject stealth overrides on every new document so hCaptcha
            # fingerprinting scripts see a real browser, not a WebDriver session.
            self.driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
                "source": """
                    Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
                    Object.defineProperty(navigator, 'languages', {get: () => ['en-GB', 'en']});
                    Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
                    window.chrome = {runtime: {}};
                    const originalQuery = window.navigator.permissions.query;
                    window.navigator.permissions.query = (parameters) =>
                        parameters.name === 'notifications'
                            ? Promise.resolve({state: Notification.permission})
                            : originalQuery(parameters);
                """
            })

        self.remote_debugging = remote_debugging and browser_type.lower() == "chrome"
        self.manual_login = manual_login and browser_type.lower() == "chrome"
        if self.driver is not None:
            self.driver.set_window_size(1600, 768)
        super().__init__(username=self.username, password=self.password, headless=headless)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        try:
            if self.remote_debugging:
                self.driver.close()
            elif self.manual_login and hasattr(self, '_nd_loop'):
                if self.driver:
                    self.driver.quit()
                self._nd_loop.call_soon_threadsafe(self._nd_loop.stop)
            else:
                self.driver.quit()
        except Exception:
            pass

    def _open_index(self, path: str, sleep_delay=None):
        port_part = f":{self.port}" if self.port else ""
        self.driver.get(f"{self.booking_url}{port_part}/{path}")
        self._wait_for_cloudflare()
        if sleep_delay:
            time.sleep(sleep_delay)

    def _wait_for_cloudflare(self, timeout=120):
        """If Cloudflare is blocking or challenging, wait for it to resolve."""
        start = time.time()
        logged = False
        retries_with_empty = 0
        while time.time() - start < timeout:
            try:
                page_src = self.driver.page_source.lower()
                title = self.driver.title.lower()
            except Exception:
                retries_with_empty += 1
                if retries_with_empty > 3:
                    self.log.warning("Browser session lost while waiting for Cloudflare.")
                    return False
                time.sleep(2)
                continue
            if not page_src and not title:
                retries_with_empty += 1
                if retries_with_empty > 5:
                    self.log.warning("Page remained blank for too long.")
                    return False
                time.sleep(2)
                continue
            retries_with_empty = 0
            is_blocked = "sorry, you have been blocked" in page_src
            is_challenge = ("just a moment" in title or "checking" in title
                           or "attention required" in title or "cloudflare" in title
                           or "cf-browser-verification" in page_src
                           or "turnstile" in page_src)
            if is_blocked or is_challenge:
                if not logged:
                    status = "BLOCKED" if is_blocked else "JS challenge"
                    self.log.info(f"Cloudflare {status} detected. Waiting for it to resolve...")
                    logged = True
                time.sleep(3)
            else:
                return True
        self.log.error("Cloudflare challenge was not resolved within timeout.")
        return False

    def _click_turnstile(self):
        """Try to click Cloudflare turnstile checkbox via JS."""
        try:
            self.driver.execute_script("""
                // Try clicking turnstile checkbox inside iframe
                var iframes = document.querySelectorAll('iframe');
                for (var f of iframes) {
                    if (f.src && f.src.includes('challenges.cloudflare')) {
                        f.click();
                        break;
                    }
                }
                // Also try direct turnstile container
                var ts = document.querySelector('.cf-turnstile');
                if (ts) ts.click();
                var cb = document.querySelector('#challenge-stage input[type="checkbox"]');
                if (cb) cb.click();
            """)
        except Exception:
            pass

    def _manual_login(self):
        """Use nodriver wrapper to pass Cloudflare and log in."""
        # Step 1: Navigate to CDC and pass Cloudflare
        self.log.info("Navigating to CDC homepage...")
        self.driver.get(self.home_url)
        time.sleep(3)

        # Wait for Cloudflare challenge to resolve (up to ~2 min)
        for attempt in range(40):
            title = self.driver.title.lower()
            if not title and not self.driver.current_url:
                # Browser tab connection lost — wait and retry
                self.log.warning("Browser tab unresponsive, waiting...")
                time.sleep(3)
                continue
            if "comfortdelgro" in title:
                self.log.info("Cloudflare passed! CDC homepage loaded.")
                break
            if attempt == 0:
                self.log.info("Waiting for Cloudflare challenge to resolve...")
            # Try to click Cloudflare turnstile checkbox if present
            if attempt % 3 == 2:
                self._click_turnstile()
            time.sleep(3)
        else:
            self.log.error("Cloudflare challenge was not resolved.")
            return False

        # Step 2: Click login and fill credentials
        from selenium.webdriver.support import expected_conditions as _EC

        try:
            trigger = selenium_common.WebDriverWait(self.driver, 10).until(
                _EC.element_to_be_clickable((By.CSS_SELECTOR, "#login .dipl_modal_trigger_element"))
            )
            trigger.click()

            learner_id_input = selenium_common.WebDriverWait(self.driver, 10).until(
                _EC.visibility_of_element_located((By.ID, "userId_4"))
            )
            password_input = selenium_common.WebDriverWait(self.driver, 5).until(
                _EC.visibility_of_element_located((By.ID, "password_4"))
            )

            learner_id_input.clear()
            learner_id_input.send_keys(self.username)
            password_input.clear()
            password_input.send_keys(self.password)

            success, _ = self.captcha_solver.solve(driver=self.driver, captcha_type="recaptcha_v2")
            if not success:
                self.log.error("Captcha solving failed. Check 2Captcha balance and API key.")
                return False

            login_btn = selenium_common.WebDriverWait(self.driver, 5).until(
                _EC.element_to_be_clickable((By.CSS_SELECTOR, "input.btn-login-submit"))
            )
            login_btn.click()
            selenium_common.dismiss_alert(driver=self.driver, timeout=5)

            # Wait for redirect to booking portal
            for _ in range(30):
                time.sleep(1)
                if "bookingportal.cdc.com.sg" in self.driver.current_url:
                    break

            current_url = self.driver.current_url
            if "bookingportal.cdc.com.sg" in current_url:
                port_match = re.search(r'bookingportal\.cdc\.com\.sg:(\d+)', current_url)
                self.port = port_match.group(1) if port_match else ""
                self.logged_in = True
                self.log.info("Login successful! Bot is now active.")
                return True
        except Exception as e:
            self.log.error(f"Automated login failed: {e}")

        self.log.error("Login failed. Check credentials or captcha solver.")
        return False

    def __str__(self):
        return super().__str__()

    def reset_state(self):
        self.reset_attributes_for_all_fieldtypes()
        self.notification_update_msg = ""
        self.has_slots_reserved = False

    def is_date_in_view(self, date_str: str, field_type: str):
        return date_str in self.get_attribute_with_fieldtype("days_in_view", field_type)

    def get_earliest_time_slots(self, sessions_data: Dict, length: int, field_type: str):
        sorted_datetimes = [(date_str, time_slot) for date_str, time_slots in sessions_data.items()
                            for time_slot in time_slots]
        sorted_datetimes.sort(key=lambda comp_date: convert_to_datetime(comp_date[0], comp_date[1]))

        return_sessions_data = {}
        step = 2 if field_type == Types.SIMULATOR else 1  # No back-to-back sessions allowed for simulator lessons

        for i in range(0, min(length * step, len(sorted_datetimes)), step):
            selected_date_str, selected_time_slot = sorted_datetimes[i]

            if selected_date_str not in return_sessions_data:
                return_sessions_data[selected_date_str] = [selected_time_slot]
            else:
                return_sessions_data[selected_date_str].append(selected_time_slot)

        return return_sessions_data

    def check_if_same_sessions(self, session0: Dict, session1: Dict):
        for date_str, time_slots in session0.items():
            if date_str not in session1:
                return True

            for time_slot in time_slots:
                if time_slot not in session1[date_str]:
                    return True

        for date_str, time_slots in session1.items():
            if date_str not in session0:
                return True

            for time_slot in time_slots:
                if time_slot not in session0[date_str]:
                    return True

        return False

    def check_call_depth(self, call_depth: int):
        if call_depth > 4:
            self.account_logout()
            self.account_login()
            return False

        return True

    def check_access_rights(self, webpage: str):
        if "Alert.aspx" in self.driver.current_url:
            self.log.info(f"You do not have access to {webpage}.")
            return False

        return True

    def check_logged_in(self):
        self._open_index("NewPortal/Booking/StatementBooking.aspx")
        # When port is empty, check that we're still on bookingportal domain
        if self.port:
            logged_in = self.port in self.driver.current_url
        else:
            logged_in = "bookingportal.cdc.com.sg" in self.driver.current_url
        if not logged_in:
            self.log.info("User has been timed out! Now logging out and in again...")
            self.account_logout()
            self.account_login()
            time.sleep(0.5)

    def dismiss_hcaptcha(self, caller_identifier: str):
        """Solve hCaptcha if present on the current page. Returns True if no captcha or solved successfully."""
        if not selenium_common.is_elem_present(self.driver, By.CSS_SELECTOR, ".h-captcha[data-sitekey]", timeout=3):
            return True
        self.log.info(f"hCaptcha detected on {caller_identifier} page. Attempting to solve...")
        success, _ = self.captcha_solver.solve(driver=self.driver, captcha_type="hcaptcha")
        if success:
            # Submit the form after solving hCaptcha (there's usually a submit button)
            submit_btn = selenium_common.is_elem_present(self.driver, By.CSS_SELECTOR,
                                                         "input[type='submit'], button[type='submit']", timeout=3)
            if submit_btn:
                submit_btn.click()
                time.sleep(1)
        return success

    def dismiss_normal_captcha(self, caller_identifier: str, solve_captcha: bool = False,
                               secondary_alert_timeout: int = 5, force_enabled: bool = False):
        is_captcha_present = selenium_common.is_elem_present(self.driver, By.ID, "ctl00_ContentPlaceHolder1_CaptchaImg",
                                                             timeout=5)
        if not is_captcha_present:
            return True

        # Check if the captcha modal is actually visible (shown by server).
        # The modal has class "modal fade" when hidden, "modal fade in" when shown,
        # and style display:block when visible.
        captcha_modal_visible = False
        try:
            result = self.driver.execute_script("""
                var modal = document.getElementById('captchaModal');
                if (!modal) return false;
                var style = window.getComputedStyle(modal);
                return style.display !== 'none' && modal.classList.contains('in');
            """)
            captcha_modal_visible = bool(result)
        except Exception:
            pass

        if not captcha_modal_visible:
            self.log.debug("Captcha element exists but modal is not visible — skipping.")
            return True

        if solve_captcha:
            success, _ = self.captcha_solver.solve(driver=self.driver, captcha_type="normal_captcha",
                                                   force_enable=force_enabled)
            if not success:
                return False

            captcha_submit_btn = selenium_common.wait_for_elem(self.driver, By.ID, "ctl00_ContentPlaceHolder1_Button1")
            captcha_submit_btn.click()
        else:
            captcha_close_btn = selenium_common.wait_for_elem(self.driver, By.CLASS_NAME, "close")
            captcha_close_btn.click()

        # dismiss alert if found
        _, alert_text = selenium_common.dismiss_alert(driver=self.driver, timeout=2)
        if "incorrect captcha" in alert_text:
            selenium_common.dismiss_alert(driver=self.driver, timeout=secondary_alert_timeout)
            self.log.info(f"Normal captcha failed for opening {caller_identifier} page.")
            return False

        return True

    def accept_terms_and_conditions(self):
        terms_checkbox = selenium_common.is_elem_present(self.driver, By.ID,
                                                         "ctl00_ContentPlaceHolder1_chkTermsAndCond")
        agree_btn = selenium_common.is_elem_present(self.driver, By.ID, "ctl00_ContentPlaceHolder1_btnAgreeTerms")
        if terms_checkbox and agree_btn:
            terms_checkbox.click()
            agree_btn.click()

    def get_course_data(self, course_element_id: Union[str, None] = None):
        course = selenium_common.is_elem_present(self.driver, By.ID, course_element_id or
                                                 "ctl00_ContentPlaceHolder1_ddlCourse")
        if not course:
            return False

        course_selection = Select(course)
        number_of_options = len(course_selection.options)

        course_data = {"course_selection": course_selection, "available_courses": []}

        for option_index in range(0, number_of_options):
            option = course_selection.options[option_index]
            course_data["available_courses"].append(str(option.text.strip()))

        return course_data

    def select_course_from_name(self, course_data: Dict, course_name: str):
        for selection_idx in range(0, len(course_data["available_courses"])):
            current_course = course_data["available_courses"][selection_idx]
            if course_name in current_course:
                course_data["course_selection"].select_by_index(selection_idx)
                return selection_idx

        return False

    def select_course_from_idx(self, course_data: Dict, course_idx: int):
        if course_idx < 0 or course_idx > len(course_data["available_courses"]):
            self.log.error(f"Course selected is out of range. {course_data['available_courses']}")
            return False

        course_data["course_selection"].select_by_index(course_idx)
        return course_data["available_courses"][course_idx]

    def open_home_page(self, sleep_delay: Union[int, None] = None):
        self.driver.get(self.home_url)
        assert "ComfortDelGro" in self.driver.title

        if sleep_delay:
            time.sleep(sleep_delay)

    def account_login(self, call_depth: int = 0):
        if call_depth > 5:
            self.log.error("Login failed after multiple attempts.")
            return False

        manual_login = self.browser_config.get("manual_login", False)
        if manual_login:
            return self._manual_login()

        from selenium.webdriver.support import expected_conditions as _EC

        # Step 1: load the home page
        self.driver.get(self.home_url)
        time.sleep(3)
        self._wait_for_cloudflare()

        # Debug: save screenshot and page source to help identify correct selectors
        self.driver.save_screenshot(os.path.join("temp", "login_page.png"))
        with open(os.path.join("temp", "login_page.html"), "w", encoding="utf-8") as f:
            f.write(self.driver.page_source)
        self.log.info(f"Saved login page screenshot and source to temp/ (URL: {self.driver.current_url})")

        # Step 2: click the login trigger element (div#login in the header).
        # There are two div#login elements on the page; the trigger span inside
        # them opens the login modal.  Click the first visible one.
        trigger = selenium_common.WebDriverWait(self.driver, 10).until(
            _EC.element_to_be_clickable((By.CSS_SELECTOR, "#login .dipl_modal_trigger_element"))
        )
        trigger.click()

        # Step 3: wait for the Learner ID input to become visible inside the modal
        learner_id_input = selenium_common.WebDriverWait(self.driver, 10).until(
            _EC.visibility_of_element_located((By.ID, "userId_4"))
        )

        # Step 4: find the password input (should already be visible at this point)
        password_input = selenium_common.WebDriverWait(self.driver, 5).until(
            _EC.visibility_of_element_located((By.ID, "password_4"))
        )

        learner_id_input.clear()
        learner_id_input.send_keys(self.username)
        password_input.clear()
        password_input.send_keys(self.password)

        success, _ = self.captcha_solver.solve(driver=self.driver, captcha_type="recaptcha_v2")
        if success:
            # Submit button: <input type="button" class="BTNSERVICE btn btn-primary btn-login-submit ...">
            login_btn = selenium_common.WebDriverWait(self.driver, 5).until(
                _EC.element_to_be_clickable((By.CSS_SELECTOR, "input.btn-login-submit"))
            )
            login_btn.click()

            _, alert_text = selenium_common.dismiss_alert(driver=self.driver, timeout=5)
            if "complete the captcha" in alert_text:
                self.log.info("Wrong captcha given.")
                self.account_logout()
                time.sleep(1)
                return self.account_login(call_depth + 1)
            else:
                # Wait for the JS form POST to redirect to bookingportal.cdc.com.sg
                try:
                    selenium_common.WebDriverWait(self.driver, 15).until(
                        _EC.url_contains("bookingportal.cdc.com.sg")
                    )
                except Exception:
                    pass

                current_url = self.driver.current_url
                if "bookingportal.cdc.com.sg" in current_url:
                    # Cloudflare may challenge on the booking portal domain
                    self._wait_for_cloudflare()
                    # Extract port if present (e.g. https://bookingportal.cdc.com.sg:8443/...)
                    current_url = self.driver.current_url
                    port_match = re.search(r'bookingportal\.cdc\.com\.sg:(\d+)', current_url)
                    self.port = port_match.group(1) if port_match else ""
                    self.logged_in = True
                    return True
                else:
                    self.account_logout()
                    time.sleep(1)
                    return self.account_login(call_depth + 1)

    def account_logout(self):
        try:
            self._open_index("NewPortal/logOut.aspx?PageName=Logout")
        except Exception:
            pass
        self.log.info("Logged out.")
        self.logged_in = False

    def open_booking_overview(self):
        self.check_logged_in()
        self._open_index("NewPortal/Booking/Dashboard.aspx")
        selenium_common.dismiss_alert(driver=self.driver, timeout=5)

    def get_reserved_lesson_date_time(self):
        rows = self.driver.find_elements(By.CSS_SELECTOR, "table#ctl00_ContentPlaceHolder1_gvReserved tr")

        for row in rows:
            td_cells = row.find_elements(By.TAG_NAME, "td")
            if len(td_cells) > 0:
                lesson_name = td_cells[4].text

                field_type = (
                    Types.SIMULATOR if "SIMULATOR" in lesson_name else
                    Types.PRACTICAL if "AUTOCAR" in lesson_name else
                    Types.PRACTICAL if "2BL" in lesson_name else
                    Types.PRACTICAL if "ONETEAM" in lesson_name else
                    Types.BTT if "BTT" in lesson_name else
                    Types.RTT if "RTT" in lesson_name else
                    Types.FTT if "FTT" in lesson_name else
                    Types.PT if "PT" in lesson_name else
                    None
                )

                if field_type and field_type != Types.PRACTICAL:
                    self.set_attribute_with_fieldtype("lesson_name", field_type, lesson_name)
                    reserved_sessions = self.get_attribute_with_fieldtype("reserved_sessions", field_type)

                    if td_cells[0].text not in reserved_sessions:
                        reserved_sessions.update(
                            {td_cells[0].text: [f"{td_cells[2].text[:-3]} - {td_cells[3].text[:-3]}"]})
                    else:
                        reserved_sessions[td_cells[0].text].append(f"{td_cells[2].text[:-3]} - {td_cells[3].text[:-3]}")

    def get_booked_lesson_date_time(self):
        rows = self.driver.find_elements(By.CSS_SELECTOR, "table#ctl00_ContentPlaceHolder1_gvBooked tr")

        for row in rows:
            td_cells = row.find_elements(By.TAG_NAME, "td")
            if len(td_cells) > 0:
                lesson_name = td_cells[4].text

                field_type = (
                    Types.SIMULATOR if "SIMULATOR" in lesson_name else
                    Types.PRACTICAL if "AUTOCAR" in lesson_name else
                    Types.PRACTICAL if "2BL" in lesson_name else
                    Types.PRACTICAL if "ONETEAM" in lesson_name else
                    Types.BTT if "BTT" in lesson_name else
                    Types.RTT if "RTT" in lesson_name else
                    Types.FTT if "FTT" in lesson_name else
                    Types.PT if "PT" in lesson_name else
                    None
                )

                if field_type:
                    self.set_attribute_with_fieldtype("lesson_name", field_type, lesson_name)
                    booked_sessions = self.get_attribute_with_fieldtype("booked_sessions", field_type)

                    if td_cells[0].text not in booked_sessions:
                        booked_sessions.update(
                            {td_cells[0].text: [f"{td_cells[2].text[:-3]} - {td_cells[3].text[:-3]}"]})
                    else:
                        booked_sessions[td_cells[0].text].append(f"{td_cells[2].text[:-3]} - {td_cells[3].text[:-3]}")

    def open_field_type_booking_page(self, field_type: str):
        return self.opening_booking_page_callback_map[field_type](field_type)

    def open_theory_test_booking_page(self, field_type: str, call_depth: int = 0):
        if not self.check_call_depth(call_depth):
            call_depth = 0
        self._open_index("NewPortal/Booking/BookingTT.aspx", sleep_delay=1)

        if not self.check_access_rights("NewPortal/Booking/BookingTT.aspx"):
            self.log.debug(f"User does not have {field_type.upper()} as an available option.")
            return False

        if not self.dismiss_normal_captcha(caller_identifier=f"{field_type.upper()} Booking", solve_captcha=False):
            return self.open_theory_test_booking_page(field_type, call_depth + 1)

        time.sleep(0.5)
        self.accept_terms_and_conditions()

        if selenium_common.is_elem_present(self.driver, By.ID, "ctl00_ContentPlaceHolder1_lblFullBookMsg"):
            self.log.info(f"No available {field_type.upper()} sessions currently.")
            return False

        test_name_element = selenium_common.wait_for_elem(self.driver, By.ID,
                                                          "ctl00_ContentPlaceHolder1_lblResAsmBlyDesc")
        test_name = test_name_element.text
        return (
                (field_type == Types.BTT and "Basic Theory Test" in test_name)
                or (field_type == Types.RTT and "Riding Theory Test" in test_name)
                or (field_type == Types.FTT and "Final Theory Test" in test_name)
        )

    def open_practical_lessons_booking_page(self, field_type: str, call_depth: int = 0):
        if not self.check_call_depth(call_depth):
            call_depth = 0
        self._open_index("NewPortal/Booking/BookingPL.aspx", sleep_delay=1)

        if not self.check_access_rights("NewPortal/Booking/BookingPL.aspx"):
            self.log.debug(f"User does not have {field_type.upper()} as an available option.")
            return False

        # The normal captcha modal (id="captchaModal") appears on page load — must dismiss it
        # BEFORE the course dropdown becomes interactive.
        if not self.dismiss_normal_captcha(caller_identifier="Practical Lessons Booking", solve_captcha=True):
            return self.open_practical_lessons_booking_page(field_type, call_depth + 1)

        # Now the dropdown (id="ctl00_ContentPlaceHolder1_ddlCourse") should be accessible
        course_data = self.get_course_data()
        if not course_data:
            self.log.error("Could not get course data after solving captcha.")
            raise Exception("Could not get course data. Program probably encountered a hCaptcha.")

        if len(course_data["available_courses"]) <= 1:
            self.log.warning(f"No {field_type.upper()} courses available.")
            return False

        # Select "03. Class 3A Motorcar" (value="AUTOCAR-C3A") — triggers AJAX __doPostBack
        if not (self.select_course_from_name(course_data, "Class 3A Motorcar") or
                self.select_course_from_idx(course_data, 1)):
            self.log.warning("Could not a select course.")
            return False

        # Wait for UpdatePanel AJAX refresh to complete
        time.sleep(2)
        loading_element = selenium_common.is_elem_present(self.driver, By.ID,
                                                          "ctl00_ContentPlaceHolder1_UpdateProgress1")
        if loading_element:
            while loading_element.is_displayed():
                time.sleep(0.5)

        if selenium_common.is_elem_present(self.driver, By.ID, "ctl00_ContentPlaceHolder1_lblFullBookMsg"):
            self.log.info("No available practical lessons currently.")
            self.notification_manager.send_notification_all(title="", msg="No available practical lessons currently")
            return False

        # Check if the user is able to book from other teams
        if selenium_common.is_elem_present(self.driver, By.ID, "ctl00_ContentPlaceHolder1_ddlOthTeamID"):
            available_teams = self.get_course_data("ctl00_ContentPlaceHolder1_ddlOthTeamID")

            if self.program_config["book_from_other_teams"] and len(available_teams["available_courses"]) > 1:
                self.get_all_session_date_times(Types.PRACTICAL)
                self.get_all_available_sessions(Types.PRACTICAL)

                available_teams_str = ""

                for idx in range(1, len(available_teams["available_courses"])):
                    available_teams = self.get_course_data("ctl00_ContentPlaceHolder1_ddlOthTeamID")
                    if len(available_teams["available_courses"]) > idx:
                        selected_team = self.select_course_from_idx(available_teams, idx)
                        available_teams_str += "=======================\n"
                        available_teams_str += f"{selected_team} has slots:\n\n"
                        time.sleep(1)

                        loading_element = selenium_common.wait_for_elem(self.driver, By.ID,
                                                                        "ctl00_ContentPlaceHolder1_UpdateProgress1")
                        while loading_element.is_displayed():
                            time.sleep(0.5)

                        team_available_sessions = {}
                        self.get_all_available_sessions(Types.PRACTICAL, team_available_sessions)

                        for available_date_str, available_time_slots in team_available_sessions.items():
                            available_teams_str += f"{available_date_str}:\n"
                            for time_slot in available_time_slots:
                                available_teams_str += f"  -> {time_slot}\n"
                        available_teams_str += "=======================\n"

                        self.get_all_session_date_times(Types.PRACTICAL)
                        self.get_all_available_sessions(Types.PRACTICAL)

                self.notification_manager.send_notification_all(
                    title=f"SESSIONS FROM OTHER TEAMS DETECTED",
                    msg=available_teams_str
                )

        return True

    def open_simulator_lessons_booking_page(self, field_type: str, call_depth: int = 0):
        if not self.check_call_depth(call_depth):
            call_depth = 0
        self._open_index("NewPortal/Booking/BookingSimulator.aspx", sleep_delay=1)

        if not self.check_access_rights("NewPortal/Booking/BookingSimulator.aspx"):
            self.log.debug(f"User does not have {field_type.upper()} as an available option.")
            return False

        # Dismiss normal captcha modal first before dropdown becomes accessible
        if not self.dismiss_normal_captcha(caller_identifier="Simulator Lessons Booking", solve_captcha=True):
            return self.open_simulator_lessons_booking_page(field_type, call_depth + 1)

        course_data = self.get_course_data()
        if not course_data:
            self.log.error("Could not get course data after solving captcha.")
            raise Exception("Could not get course data. Program probably encountered a hCaptcha.")

        if len(course_data["available_courses"]) <= 1:
            self.log.warning(f"No {field_type.upper()} courses available.")
            return False

        if not (self.select_course_from_name(course_data, "Simulator Course - Car (School)") or
                self.select_course_from_idx(course_data, 1)):
            self.log.warning("Could not a select course.")
            return False

        # Wait for UpdatePanel AJAX refresh
        time.sleep(2)
        loading_element = selenium_common.is_elem_present(self.driver, By.ID,
                                                          "ctl00_ContentPlaceHolder1_UpdateProgress1")
        if loading_element:
            while loading_element.is_displayed():
                time.sleep(0.5)

        if selenium_common.is_elem_present(self.driver, By.ID, "ctl00_ContentPlaceHolder1_lblFullBookMsg"):
            self.log.info("No available simulator lessons currently.")
            return False

        return True

    def open_practical_test_booking_page(self, field_type: str, call_depth: int = 0):
        if "REVISION" in self.lesson_name_practical:
            self.log.info("No practical lesson available for user, seems user has completed practical lessons")
            return False

        if not self.check_call_depth(call_depth):
            call_depth = 0
        self._open_index("NewPortal/Booking/BookingPT.aspx", sleep_delay=1)

        if not self.check_access_rights("NewPortal/Booking/BookingPT.aspx"):
            self.log.debug(f"User does not have {field_type.upper()} as an available option.")
            return False

        if not self.dismiss_normal_captcha(caller_identifier="Practical Test Booking", solve_captcha=True):
            return self.open_practical_test_booking_page(field_type, call_depth + 1)

        time.sleep(0.5)
        self.accept_terms_and_conditions()

        if selenium_common.is_elem_present(self.driver, By.ID, "ctl00_ContentPlaceHolder1_lblFullBookMsg"):
            self.log.info(f"No available {field_type.upper()} sessions currently.")
            return False

        return True

    def get_all_session_date_times(self, field_type: str):
        for row in self.driver.find_elements(By.CSS_SELECTOR, "table#ctl00_ContentPlaceHolder1_gvLatestav tr"):
            th_cells = row.find_elements(By.TAG_NAME, "th")

            selected_times_array = self.get_attribute_with_fieldtype("times_in_view", field_type)
            selected_days_array = self.get_attribute_with_fieldtype("days_in_view", field_type)

            for i in range(2, len(th_cells)):
                selected_time_str = str(th_cells[i].text).split("\n")[1]
                if selected_time_str not in selected_times_array:
                    selected_times_array.append(selected_time_str)

            td_cells = row.find_elements(By.TAG_NAME, "td")
            if td_cells:
                selected_day_str = td_cells[0].text
                if selected_day_str not in selected_days_array:
                    selected_days_array.append(selected_day_str)

    def get_all_available_sessions(self, field_type: str, local_tb: Dict = None):
        input_elements = self.driver.find_elements(By.TAG_NAME, "input")
        last_practical_input_element = None
        has_booked_lessons_in_view = False

        for input_element in input_elements:
            # Images1.gif -> available slot
            # Images2.gif -> reserved slot
            # Images3.gif -> booked slot
            input_element_src = input_element.get_attribute("src")
            if any(gif in input_element_src for gif in ["Images1.gif", "Images2.gif", "Images3.gif"]):
                # e.g. ctl00_ContentPlaceHolder1_gvLatestav_ctl02_btnSession4 (02 is row, 4 is column)
                element_id = str(input_element.get_attribute("id"))
                element_id_spliced = element_id.split('_')
                # row = int(element_id_spliced[3][-2:]) - 2
                column = int(element_id_spliced[-1][10:]) - 1

                parent_table = input_element.find_element(By.XPATH, "../../..")
                parent_row = input_element.find_element(By.XPATH, "../..")
                td_cells = parent_row.find_elements(By.TAG_NAME, "td")

                tr_rows = parent_table.find_elements(By.TAG_NAME, "tr")
                th_cells = tr_rows[0].find_elements(By.TAG_NAME, "th")

                available_session_date = td_cells[0].text
                start_col = 4 if field_type == Types.SIMULATOR else 2
                available_session_time = str(th_cells[column + start_col].text).split("\n")[1]

                web_elements_in_view = {} if local_tb is not None else self.get_attribute_with_fieldtype(
                    "web_elements_in_view", field_type)
                web_element_key = f"{available_session_date} : {available_session_time}"
                if web_element_key not in web_elements_in_view:
                    web_elements_in_view.update({web_element_key: element_id})

                if "Images1.gif" in input_element_src:
                    available_sessions = local_tb if local_tb is not None else self.get_attribute_with_fieldtype(
                        "available_sessions", field_type)

                    last_practical_input_element = (
                        input_element if field_type in [Types.PRACTICAL, Types.PT, Types.SIMULATOR] else None
                    )

                    if available_session_date not in available_sessions:
                        available_sessions.update({available_session_date: [available_session_time]})
                    elif available_session_time not in available_sessions[available_session_date]:
                        available_sessions[available_session_date].append(available_session_time)
                elif "Images2.gif" in input_element_src:
                    pass
                elif "Images3.gif" in input_element_src:
                    has_booked_lessons_in_view = True

        booked_sessions = self.get_attribute_with_fieldtype("booked_sessions", field_type)
        if last_practical_input_element is None or has_booked_lessons_in_view or booked_sessions:
            return

        # check if sessions can be booked, else skip (e.g.
        # practical: no PDL for lesson 6
        # pt: simulator modules not done
        # simulator: 5th practical lesson not done)
        last_practical_input_element_id = last_practical_input_element.get_attribute("id")
        try:
            self.log.info(f"Attempting to reserve a session to check if user can book {field_type.upper()}")
            last_practical_input_element.click()
            WebDriverWait(self.driver, 5).until(EC.alert_is_present())

            alert = self.driver.switch_to.alert
            self.log.warning(f"User can't book {field_type.upper()} because '{alert.text}'")
            self.set_attribute_with_fieldtype("can_book_next", field_type, False)
            alert.accept()
        except selenium_common.TimeoutException:
            # if no alert, means user could book session. Now we have to unreserve it again.
            self.driver.find_element(By.ID, last_practical_input_element_id).click()
            self.log.info("Reverted reservation of session successfully")
            time.sleep(2)

    def create_notification_update(self, field_type: str):
        earlier_sessions = self.get_attribute_with_fieldtype("earlier_sessions", field_type)
        booked_sessions = self.get_attribute_with_fieldtype("booked_sessions", field_type)
        reserved_sessions = self.get_attribute_with_fieldtype("reserved_sessions", field_type)

        notif_msg = ""

        notif_msg += "\n=======================\n"
        notif_msg += f"{field_type.upper()} UPDATE\n"
        notif_msg += "=======================\n\n"

        notif_msg += "--------------------------\n"
        notif_msg += "Booked sessions:\n"
        for booked_date_str, booked_time_slots in booked_sessions.items():
            notif_msg += f"{booked_date_str}:\n"
            for time_slot in booked_time_slots:
                notif_msg += f"  -> {time_slot}\n"
        notif_msg += "--------------------------\n"

        notif_msg += "--------------------------\n"
        notif_msg += "Reserved sessions:\n"
        for reserved_date_str, reserved_time_slots in reserved_sessions.items():
            notif_msg += f"{reserved_date_str}:\n"
            for time_slot in reserved_time_slots:
                self.has_slots_reserved = True
                notif_msg += f"  -> {time_slot}\n"
        notif_msg += "--------------------------\n\n"

        notif_msg += "Available sessions:\n"
        for earlier_date_str, earlier_time_slots in earlier_sessions.items():
            notif_msg += f"{earlier_date_str}:\n"
            for time_slot in earlier_time_slots:
                notif_msg += f"  -> {time_slot}\n"
            notif_msg += "\n"
        notif_msg += "\n"

        self.notification_update_msg += notif_msg

        return notif_msg

    def update_earlier_sessions(self, field_type: str):
        available_sessions = self.get_attribute_with_fieldtype("available_sessions", field_type)

        booked_sessions = self.get_attribute_with_fieldtype("booked_sessions", field_type)
        earlier_sessions = {}

        if len(booked_sessions.keys()) > 0:
            for available_date_str, available_time_slots in available_sessions.items():
                available_date = convert_to_datetime(available_date_str)

                for booked_date_str in booked_sessions:
                    booked_date = convert_to_datetime(booked_date_str)

                    valid_booked_date = (available_date < booked_date) or (
                            self.reserve_for_same_day and available_date == booked_date)
                    if valid_booked_date and available_date_str not in earlier_sessions:
                        earlier_sessions[available_date_str] = list(available_time_slots)

            self.set_attribute_with_fieldtype("earlier_sessions", field_type, dict(earlier_sessions))
        else:
            self.set_attribute_with_fieldtype("earlier_sessions", field_type, dict(available_sessions))

    def flush_notification_update(self):
        if self.notification_update_msg != "":
            self.notification_manager.send_notification_all(
                title=f"{datetime.datetime.now()}",
                msg=self.notification_update_msg
            )

            if self.has_slots_reserved:
                self.notification_manager.send_notification_all(
                    title=f"RESERVED SLOTS DETECTED",
                    msg="You have outstanding slots reserved! "
                        "Please log in to the website and confirm these reservations else they will be forfeited."
                )
        self.reset_state()

    def check_if_earlier_available_sessions(self, field_type: str):
        self.update_earlier_sessions(field_type)

        available_sessions = self.get_attribute_with_fieldtype("available_sessions", field_type)
        web_elements_in_view = self.get_attribute_with_fieldtype("web_elements_in_view", field_type)

        earlier_sessions = self.get_attribute_with_fieldtype("earlier_sessions", field_type)
        reserved_sessions = self.get_attribute_with_fieldtype("reserved_sessions", field_type)

        if not self.check_if_same_sessions(self.get_attribute_with_fieldtype("cached_earlier_sessions", field_type),
                                           earlier_sessions):
            return False

        number_of_slots_needed = self.program_config["slots_per_type"][field_type]
        can_book_next = getattr(self, f"can_book_next_{field_type}", True)
        if self.auto_reserve and number_of_slots_needed > 0 and can_book_next:
            earliest_sessions_to_be_reserved = self.get_earliest_time_slots(earlier_sessions, number_of_slots_needed,
                                                                            field_type)
            to_be_removed_reservations = {}

            for reserved_date_str, reserved_time_slots in reserved_sessions.items():
                if not self.is_date_in_view(reserved_date_str, field_type):
                    number_of_slots_needed -= len(reserved_time_slots)
                    continue

                reserved_date = convert_to_datetime(reserved_date_str)

                for earliest_date_str in earliest_sessions_to_be_reserved:
                    earliest_date = convert_to_datetime(earliest_date_str)
                    if reserved_date <= earliest_date:
                        number_of_slots_needed -= len(reserved_time_slots)
                        break
                else:  # only executed if reserved date is not the earliest session
                    to_be_removed_reservations.update({reserved_date_str: []})
                    for reserved_time_slot in reserved_time_slots:
                        input_element_id = web_elements_in_view[f"{reserved_date_str} : {reserved_time_slot}"]
                        input_element = selenium_common.wait_for_elem(self.driver, By.ID, input_element_id)
                        input_element.click()

                        alert_found, alert_text = selenium_common.dismiss_alert(self.driver, timeout=10)
                        if alert_found:
                            self.log.error(
                                f"Failed to unreserve a {field_type.upper()} slot on "
                                f"{reserved_date_str} : {reserved_time_slot}. Reason: {alert_text}")
                            number_of_slots_needed -= 1
                            break
                        else:
                            self.log.info(
                                f"Successfully reserved a {field_type.upper()} slot on "
                                f"{reserved_date_str} : {reserved_time_slot}.")
                            to_be_removed_reservations[reserved_date_str].append(reserved_time_slot)

            for date_str, time_slots in to_be_removed_reservations.items():
                if date_str not in available_sessions:
                    available_sessions.update({date_str: list(time_slots)})

                for time_slot in time_slots:
                    reserved_sessions[date_str].remove(time_slot)
                    available_sessions[date_str].append(time_slot)
                if len(reserved_sessions[date_str]) == 0:
                    del reserved_sessions[date_str]

            if number_of_slots_needed > 0:
                self.log.info(f"Number of slots to reserve for {field_type.upper()} is: {number_of_slots_needed}")
                earliest_sessions_to_be_reserved = self.get_earliest_time_slots(earlier_sessions,
                                                                                number_of_slots_needed, field_type)

                for date_str, time_slots in earliest_sessions_to_be_reserved.items():
                    should_break_outer = False
                    for time_slot in time_slots:
                        input_element_id = web_elements_in_view[f"{date_str} : {time_slot}"]
                        input_element = selenium_common.wait_for_elem(self.driver, By.ID, input_element_id)
                        input_element.click()
                        self.log.info(
                            f"Attempting to reserve a {field_type.upper()} slot on {date_str} : {time_slot}.")

                        alert_found, alert_text = selenium_common.dismiss_alert(self.driver, timeout=10)
                        if alert_found and "non-computerised" in alert_text:
                            alert_found, alert_text = selenium_common.dismiss_alert(self.driver, timeout=10)

                        if alert_found:
                            self.log.error(
                                f"Failed to reserve a {field_type.upper()} slot on {date_str} : {time_slot}. "
                                f"Reason: {alert_text}")
                            if any(e in alert_text for e in ["Store Value:", "before", "exceeded the maximum number"]):
                                should_break_outer = True
                                break
                            elif "Back to Back session is not allowed" in alert_text:  # for simulator
                                continue
                        else:
                            # Successfully reserved — record immediately
                            if date_str not in reserved_sessions:
                                reserved_sessions[date_str] = [time_slot]
                            else:
                                reserved_sessions[date_str].append(time_slot)

                            if date_str in available_sessions and time_slot in available_sessions[date_str]:
                                available_sessions[date_str].remove(time_slot)
                                if len(available_sessions[date_str]) == 0:
                                    del available_sessions[date_str]

                    if should_break_outer:
                        break

        self.set_attribute_with_fieldtype("reserved_sessions", field_type, dict(reserved_sessions))
        self.set_attribute_with_fieldtype("available_sessions", field_type, dict(available_sessions))
        self.update_earlier_sessions(field_type)
        self.set_attribute_with_fieldtype("cached_earlier_sessions", field_type,
                                          dict(self.get_attribute_with_fieldtype("earlier_sessions", field_type)))
        notif_msg = self.create_notification_update(field_type)
        self.log.info(
            f"There are updates to {field_type.upper()} available sessions. More info here: \n{notif_msg}")

        return True
