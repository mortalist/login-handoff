"""Localhost test site with dummy accounts (see sites.test.json). Nothing here is a real credential.
  /login   one-step form      /login2  two-step (id -> 다음 -> password)
  /signup  password + confirm password     /consent  terms checkboxes
  /login-hop  id step, then 302 to http://localhost:8765/login (other origin: must not be typed into)
"""
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs

ACCOUNT, PW = "tester@example.test", "fixture-pw-1234"
TG_ACCOUNT, TG_PW = "tg-tester", "tg-test-1234"  # type these on Telegram in --telegram tests

HEAD = "<html><head><meta charset=utf-8><title>Test</title></head><body>"
NAV = "<nav><input type=search placeholder='사이트 검색'><button>검색</button> <a href='#'>회원가입</a></nav>"
ONE = HEAD + NAV + """<h1>로그인</h1>{err}<form method=post action=/login>
<label>아이디(이메일) <input name=uid></label><br>
<label>비밀번호 <input type=password name=pw></label><br>
<button type=button>카카오로 로그인</button> <button type=submit>로그인</button></form></body></html>"""
STEP1 = HEAD + NAV + """<h1>Sign in</h1><form method=post action=/login2>
<input name=identifier placeholder='Email or phone' aria-label='Email or phone'>
<button type=button>Create account</button> <button type=submit>다음</button></form></body></html>"""
STEP2 = HEAD + """<h1>Welcome {uid}</h1>{err}<form method=post action=/login2pw>
<input type=hidden name=uid value='{uid}'>
<input type=password name=Passwd aria-label='Enter your password'>
<div role=button tabindex=0 onclick='this.closest("form").submit()'>Next</div></form></body></html>"""
SIGNUP = HEAD + NAV + """<h1>회원가입</h1>{err}<form method=post action=/signup>
<label>아이디(이메일) <input name=uid></label><br>
<label>비밀번호 <input type=password name=pw></label><br>
<label>비밀번호 확인 <input type=password name=pw2></label><br>
<button type=submit>가입하기</button></form></body></html>"""
# Consent page: required x2, optional x1, select-all; one checkbox is visually hidden (custom style).
CONSENT = HEAD + NAV + """<h1>약관 동의</h1>{err}<form method=post action=/consent>
<label><input type=checkbox id=all onclick="document.querySelectorAll('.c').forEach(c=>c.checked=this.checked)"> 전체 동의</label><hr>
<label><input type=checkbox class=c name=terms> [필수] 서비스 이용약관 동의</label><br>
<label><input type=checkbox class=c name=privacy style="opacity:0;width:0;height:0;position:absolute">
  <span>☐</span> [필수] 개인정보 수집·이용 동의</label><br>
<label><input type=checkbox class=c name=marketing> [선택] 마케팅 정보 수신 동의</label><br>
<button type=button>약관 전문 보기</button> <button type=submit>동의하고 계속</button></form></body></html>"""
OK = HEAD + "<h1>대시보드</h1><p>로그인 성공: {uid}</p></body></html>"
ERR = "<p style=color:red>아이디 또는 비밀번호가 틀렸습니다</p>"


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass  # keep request bodies out of stdout

    def send(self, html):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(html.encode())

    def do_GET(self):
        if self.path.startswith("/login-hop"):
            return self.send(STEP1.replace("/login2", "/login-hop"))
        if self.path.startswith("/consent"):
            return self.send(CONSENT.format(err=""))
        if self.path.startswith("/signup"):
            return self.send(SIGNUP.format(err=""))
        self.send(STEP1 if self.path.startswith("/login2") else ONE.format(err=""))

    def do_POST(self):
        f = {k: v[0] for k, v in parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode()).items()}
        if self.path == "/consent":
            ok = f.get("terms") == "on" and f.get("privacy") == "on"
            out = os.environ.get("LH_TEST_OUT")
            if out:
                with open(out, "a") as fh:
                    fh.write(f"consent required_ok={ok} marketing={f.get('marketing') == 'on'}\n")
            return self.send(OK.format(uid="consent done") if ok else CONSENT.format(err=ERR))
        if self.path == "/signup":
            ok = f.get("pw") == f.get("pw2") == PW
            return self.send(OK.format(uid="signup done") if ok else SIGNUP.format(err=ERR))
        if self.path == "/login-hop":
            self.send_response(302)
            self.send_header("Location", "http://localhost:8765/login")
            return self.end_headers()
        if self.path == "/login":
            ok = (f.get("uid"), f.get("pw")) in ((ACCOUNT, PW), (TG_ACCOUNT, TG_PW))
            self.send(OK.format(uid=f.get("uid")) if ok else ONE.format(err=ERR))
        elif self.path == "/login2":
            self.send(STEP2.format(uid=f.get("identifier", ""), err=""))
        else:
            ok = (f.get("uid"), f.get("Passwd")) in ((ACCOUNT, PW), (TG_ACCOUNT, TG_PW))
            self.send(OK.format(uid=f.get("uid")) if ok else STEP2.format(uid=f.get("uid", ""), err=ERR))


HTTPServer(("127.0.0.1", 8765), H).serve_forever()
