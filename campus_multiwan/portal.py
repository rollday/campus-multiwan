from getpass import GetPassWarning, getpass
from http.client import HTTPConnection, HTTPSConnection, HTTPException
from http.cookies import SimpleCookie
import json
import re
import sys
import time
from urllib.parse import quote, urlencode, urlsplit
import warnings


def encode_component(value):
    return quote(value, safe="-_.!~*'()")


class Portal:
    def __init__(self, origin, probe_url, probe_ip):
        self.origin = origin
        self.probe_url = probe_url
        self.probe_ip = probe_ip
        self.referer = origin + "/eportal/index.jsp"
        self.cookies = SimpleCookie()

    def fetch(self, url, payload=None, *, portal=False):
        address = urlsplit(url)
        headers = {
            "Host": address.netloc,
            "User-Agent": "Mozilla/5.0 CampusMultiWAN/1.0",
            "Accept": "*/*",
            "Cache-Control": "no-cache",
        }
        if portal:
            if f"{address.scheme}://{address.netloc}" != self.origin:
                raise RuntimeError("Unexpected portal origin")
            headers["Referer"] = self.referer
            if self.cookies:
                headers["Cookie"] = "; ".join(
                    f"{cookie.key}={cookie.coded_value}" for cookie in self.cookies.values()
                )
        if payload is not None:
            if not portal:
                raise RuntimeError("Portal form must be sent to the configured origin")
            headers["Origin"] = self.origin
            headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
        connection_type = HTTPSConnection if address.scheme == "https" else HTTPConnection
        host = address.hostname if portal else self.probe_ip
        path = (address.path or "/") + ("?" + address.query if address.query else "")
        connection = connection_type(host, address.port, timeout=6)
        try:
            connection.request("GET" if payload is None else "POST", path, payload, headers)
            with connection.getresponse() as response:
                if portal:
                    for value in response.headers.get_all("Set-Cookie", []):
                        self.cookies.load(value)
                raw = response.read(192_000)
                charset = response.headers.get_content_charset() or "utf-8"
                try:
                    body = raw.decode(charset)
                except (LookupError, UnicodeDecodeError):
                    body = raw.decode("gb18030", errors="replace")
                return response.status, response.headers.get("Location"), body
        except HTTPException:
            raise RuntimeError("The portal or probe returned an invalid HTTP response") from None
        finally:
            connection.close()

    def api(self, method, body=b"", *, query=""):
        url = f"{self.origin}/eportal/InterFace.do?method={method}{query}"
        code, _, response = self.fetch(url, body, portal=True)
        if code != 200:
            raise RuntimeError(f"Portal {method} returned HTTP {code}")
        try:
            result = json.loads(response)
        except ValueError:
            raise RuntimeError(f"Portal {method} did not return JSON") from None
        if not isinstance(result, dict):
            raise RuntimeError(f"Portal {method} returned an unexpected response")
        return result

    def login(self):
        code, redirect, body = self.fetch(self.probe_url)
        if code == 204:
            raise RuntimeError("This WAN already passes the Internet probe")
        if not redirect:
            match = re.search(r"""location\.href\s*=\s*['"]([^'"]+)""", body)
            if not match:
                raise RuntimeError("No Ruijie portal redirect from the configured probe")
            redirect = match.group(1)
        url = urlsplit(redirect)
        if url.path != "/eportal/index.jsp" or not url.query or url.fragment:
            raise RuntimeError("Unexpected login URL from the portal")
        self.referer = redirect
        page_status, _, _ = self.fetch(redirect, portal=True)
        if page_status != 200:
            raise RuntimeError(f"Portal login page returned HTTP {page_status}")
        encoded_query = encode_component(url.query)
        page = self.api("pageInfo", f"queryString={encoded_query}".encode())
        services = self.api("getServices", query=f"&queryString={encoded_query}")
        if (
            page.get("passwordEncrypt") != "false"
            or page.get("validCodeUrl")
            or page.get("prefixName") not in (None, "false")
            or services.get("isService") != "false"
            or "net_access_type" in (services.get("serviceContent") or "")
        ):
            raise RuntimeError("This portal profile requires additional login options. Use its official login page.")

        if not sys.stdin.isatty():
            raise RuntimeError("Run login from an interactive terminal")
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            account = getpass("Campus account: ")
            password = getpass("Campus password: ")
        if not account or not password or account != account.strip():
            raise ValueError("Enter a non-empty account and password without surrounding account whitespace")

        fields = {
            "userId": account,
            "password": password,
            "service": "",
            "queryString": url.query,
            "operatorPwd": "",
            "operatorUserId": "",
            "validcode": "",
            "passwordEncrypt": "false",
        }
        payload = "&".join(
            f"{key}={encode_component(encode_component(value))}" for key, value in fields.items()
        ).encode()
        result = self.api("login", payload)
        if result.get("result") != "success":
            message = str(result.get("message") or "The portal refused the login")
            for secret in (account, password):
                message = message.replace(secret, "[redacted]")
            message = re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", message).strip()
            raise RuntimeError(message[:160])
        for _ in range(4):
            if self.fetch(self.probe_url)[0] == 204:
                print("Portal login accepted. Internet probe returned 204.")
                return
            time.sleep(1)
        raise RuntimeError("Portal login accepted. Internet probe has not returned 204 yet.")

    def logout(self, source_ips):
        state = self.api("getOnlineUserInfo", b"userIndex=")
        if (
            not state.get("userIndex")
            or state.get("userIp") not in source_ips
            or state.get("result") not in ("success", "wait")
        ):
            raise RuntimeError("No confirmed portal session for this WAN")
        result = self.api("logout", urlencode({"userIndex": state["userIndex"]}).encode())
        if result.get("result") != "success":
            raise RuntimeError("Portal refused to log out this WAN")
        print("Portal session logged out.")
