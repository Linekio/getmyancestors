# global imports
import http.server
import sys
import threading
import time
from urllib.parse import urlencode, urlparse, parse_qs
import webbrowser

import requests
from fake_useragent import UserAgent

from requests_ratelimiter import LimiterAdapter

# local imports
from getmyancestors.classes.translation import translations

DEFAULT_CLIENT_ID = "a02j000000KTRjpAAH"
DEFAULT_REDIRECT_URI = "http://localhost:5000"
AUTHORIZATION_URL = "https://ident.familysearch.org/cis-web/oauth2/v3/authorization"
TOKEN_URL = "https://ident.familysearch.org/cis-web/oauth2/v3/token"
SCOPE = "openid profile email qualifies_for_affiliate_account country"
LOGIN_TIMEOUT = 300  # seconds to wait for the user to sign in in the browser


class Session(requests.Session):
    """Create a FamilySearch session

    Signing in happens in the user's web browser (OAuth2 authorization code
    flow): FamilySearch no longer accepts a username/password POST from
    scripts.
    :param username and password: ignored, kept for backward compatibility
    :param verbose: True to active verbose mode
    :param logfile: a file object or similar
    :param timeout: time before retry a request
    """

    def __init__(
        self,
        username=None,
        password=None,
        client_id=None,
        redirect_uri=None,
        verbose=False,
        logfile=False,
        timeout=60,
        rate_limit=None,
        delay=0.1,
    ):
        super().__init__()
        self.username = username
        self.password = password
        self.client_id = client_id or DEFAULT_CLIENT_ID
        self.redirect_uri = redirect_uri or DEFAULT_REDIRECT_URI
        self.verbose = verbose
        self.logfile = logfile
        self.timeout = timeout
        self.delay = delay
        self.fid = self.lang = self.display_name = None
        self.counter = 0
        self.headers = {"User-Agent": UserAgent().firefox}
        self._login_lock = threading.Lock()

        # Apply a rate-limit (max # requests per second) to all endpoints
        if rate_limit:
            adapter = LimiterAdapter(per_second=rate_limit)
            self.mount('http://', adapter)
            self.mount('https://', adapter)

        self.login()

    @property
    def logged(self):
        return "Authorization" in self.headers

    def write_log(self, text):
        """write text in the log file"""
        log = "[%s]: %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), text)
        if self.verbose:
            sys.stderr.write(log)
        if self.logfile:
            self.logfile.write(log)

    def login(self):
        """retrieve a FamilySearch access token by signing in in the browser
        (https://www.familysearch.org/developers/docs/guides/authentication)
        """
        url = AUTHORIZATION_URL + "?" + urlencode(
            {
                "response_type": "code",
                "scope": SCOPE,
                "client_id": self.client_id,
                "redirect_uri": self.redirect_uri,
            }
        )
        print(
            "Sign in to FamilySearch in your web browser. "
            "If it does not open by itself, open this URL:\n" + url,
            file=sys.stderr,
        )
        try:
            webbrowser.open(url)
        except webbrowser.Error:
            pass

        redirect = urlparse(self.redirect_uri)
        if redirect.hostname in ("localhost", "127.0.0.1"):
            result = self._wait_for_code(redirect.port or 80)
        else:
            # a redirect page we cannot listen on: ask for its URL
            pasted = input(
                "Paste the address of the page FamilySearch sent you to: "
            ).strip()
            query = parse_qs(urlparse(pasted).query)
            result = {
                key: query[key][0]
                for key in ("code", "error", "error_description")
                if key in query
            }
            if not result and pasted:
                result = {"code": pasted}

        if "code" not in result:
            self.write_log(
                "No authorization code: "
                + result.get("error_description", result.get("error", "timeout"))
            )
            return

        self.write_log("Exchanging for an access token: " + TOKEN_URL)
        try:
            res = self.post(
                TOKEN_URL,
                data={
                    "grant_type": "authorization_code",
                    "client_id": self.client_id,
                    "code": result["code"],
                    "redirect_uri": self.redirect_uri,
                },
                headers=self.headers,
            )
            data = res.json()
        except (requests.exceptions.RequestException, ValueError) as e:
            self.write_log("Token request failed: %s" % e)
            return
        if "access_token" not in data:
            self.write_log(data.get("error_description") or res.text)
            return
        self.headers.update({"Authorization": f"Bearer {data['access_token']}"})
        self.set_current()

    def _wait_for_code(self, port):
        """serve the OAuth redirect on localhost until it brings a code"""
        result = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                query = parse_qs(urlparse(self.path).query)
                for key in ("code", "error", "error_description"):
                    if key in query:
                        result[key] = query[key][0]
                if "code" in result:
                    message = "Signed in. You can close this tab."
                elif "error" in result:
                    message = "FamilySearch returned an error: " + result.get(
                        "error_description", result["error"]
                    )
                else:
                    message = "Waiting for FamilySearch..."
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(
                    ("<h2>%s</h2>" % message.replace("<", "&lt;")).encode()
                )

            def log_message(self, *args):
                pass

        try:
            server = http.server.HTTPServer(("127.0.0.1", port), Handler)
        except OSError as e:
            self.write_log("Cannot listen on port %s: %s" % (port, e))
            return result
        server.timeout = 1
        deadline = time.time() + LOGIN_TIMEOUT
        with server:
            while time.time() < deadline and not result:
                server.handle_request()
        return result

    def relogin(self, expired_auth):
        """sign in again after a 401, once for all threads that got it"""
        with self._login_lock:
            if self.headers.get("Authorization") == expired_auth:
                self.login()

    def get_url(self, url, headers=None, no_api=False):
        """retrieve JSON structure from a FamilySearch URL"""
        self.counter += 1
        if headers is None:
            headers = {"Accept": "application/x-gedcomx-v1+json"}
        headers.update(self.headers)
        base = "https://api.familysearch.org"
        if no_api:
            base = "https://familysearch.org"
        for attempt in range(10):
            try:
                self.write_log("Downloading: " + url)
                r = self.get(base + url, timeout=self.timeout, headers=headers)
            except requests.exceptions.ReadTimeout:
                self.write_log("Read timed out")
                continue
            except requests.exceptions.ConnectionError:
                self.write_log("Connection aborted")
                time.sleep(self.timeout)
                continue
            self.write_log("Status code: %s" % r.status_code)
            if r.status_code == 204:
                return None
            if r.status_code in {404, 405, 410}:
                self.write_log("WARNING: " + url)
                return None
            if r.status_code == 500:
                self.write_log("WARNING: HTTP 500 from " + url)
                time.sleep(self.timeout)
                continue
            if r.status_code == 401:
                self.relogin(headers.get("Authorization"))
                headers.update(self.headers)
                continue
            try:
                r.raise_for_status()
            except requests.exceptions.HTTPError:
                self.write_log("HTTPError")
                if r.status_code == 403:
                    if (
                        "message" in r.json()["errors"][0]
                        and r.json()["errors"][0]["message"]
                        == "Unable to get ordinances."
                    ):
                        self.write_log(
                            "Unable to get ordinances. "
                            "Try with an LDS account or without option -c."
                        )
                        return "error"
                    self.write_log(
                        "WARNING: code 403 from %s %s"
                        % (url, r.json()["errors"][0]["message"] or "")
                    )
                    return None
                time.sleep(self.timeout)
                continue
            try:
                return r.json()
            except Exception as e:
                self.write_log("WARNING: corrupted file from %s, error: %s" % (url, e))
                return None
        self.write_log("WARNING: max retries exceeded for %s" % url)
        return None

    def set_current(self):
        """retrieve FamilySearch current user ID, name and language"""
        url = "/platform/users/current"
        data = self.get_url(url)
        if data:
            self.fid = data["users"][0]["personId"]
            self.lang = data["users"][0]["preferredLanguage"]
            self.display_name = data["users"][0]["displayName"]

    def _(self, string):
        """translate a string into user's language
        TODO replace translation file for gettext format
        """
        if string in translations and self.lang in translations[string]:
            return translations[string][self.lang]
        return string
