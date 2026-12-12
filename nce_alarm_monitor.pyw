"""
NCE Alarm Monitor - LR / FTTS
بوكس صغير دايما على جنب الشاشة:
  - الواقع مبيدخلش القايمة غير لما يفضل واقع ALERT_AFTER_MINUTES دقيقة متواصلة (وساعتها تظهر رسالة + نغمة).
    لو اختفى قبل كده العداد بيتصفر، ولو وقع تاني بيعد من الاول.
  - احمر    = واقع ولسه موجود (مينفعش يتشال).
  - برتقاني = اختفى من المونيتر، وبيستنى RECOVER_CONFIRM_MINUTES دقيقة يتأكد انه مش راجع (منع الـ flapping).
              لو رجع فى المدة دي بيرجع احمر والعداد بيتصفر ويبدأ من الاول.
  - كل صف فيه: بقاله واقع قد ايه + الساعة اللي وقع فيها.
  - اخضر    = اتأكد انه اتصلح. دوس على علامة صح ✓ عشان يتشال من القايمة.
علامة (–) بتحوّل البوكس لدايرة صغيرة في نفس مكانه (لونها ورقمها بيبينوا الحالة)، ودوس عليها يرجع يتفتح.
علامة (x) بتقفل البرنامج (بتسأل الاول عشان ماتقفلش بالغلط).

التشغيل: دبل كليك على ملف nce_alarm_monitor.pyw (من غير شاشة CMD). نفس الكود، بس امتداد .pyw بيقفل الـ CMD.
اول مرة: هيفتح نافذة كروم خاصة بالبرنامج، سجل فيها دخول NCE وافتح الـ view.
للتشخيص من CMD:  python nce_alarm_monitor.pyw --debug   |   لتجربة الشكل: --test
"""

import base64
import json
import struct
import zlib
import os
import queue
import re
import difflib
import socket
import subprocess
import sys
import threading
import time
import traceback
import uuid
import urllib.request
from datetime import datetime, timedelta

# ===================== التحديث التلقائي من GitHub =====================
AUTO_UPDATE = True
SPLASH = True          # شاشة الأنيميشن وقت فحص التحديث (--no-splash من الـ CMD بيقفلها)
UPDATE_URL = "https://raw.githubusercontent.com/ahmedmokhtar99/nce-monitor/main/nce_alarm_monitor.pyw"


def _http_get(url, timeout=10, accept=None):
    """urllib عادي، ولو فشل بسبب الـ Proxy (407 أو مفيش اتصال) بيجرّب PowerShell بحساب ويندوز الحالي من غير باسورد.
    ردود السيرفر الحقيقية (404 / 403) مش بتروح للـ PowerShell."""
    hdr = {"User-Agent": "nce-updater", "Cache-Control": "no-cache", "Pragma": "no-cache"}
    if accept:
        hdr["Accept"] = accept
    req = urllib.request.Request(url, headers=hdr)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as first:
        if first.code != 407:
            raise
        err = first
    except Exception as first:
        err = first
    if os.name != "nt":
        raise err
    tmp = os.path.join(os.environ.get("TEMP") or os.path.dirname(os.path.abspath(sys.argv[0])), "nce_update_dl.tmp")
    ps = ("$ErrorActionPreference='Stop';"
          "[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12;"
          "$w=New-Object System.Net.WebClient;"
          "$w.Headers.Add('User-Agent','nce-updater');" + ("$w.Headers.Add('Accept','%s');" % accept if accept else "") +
          "$p=[System.Net.WebRequest]::GetSystemWebProxy();"
          "$p.Credentials=[System.Net.CredentialCache]::DefaultCredentials;"
          "$w.Proxy=$p;$w.DownloadFile('%s','%s')" % (url, tmp))
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps],
                       check=True, timeout=25, creationflags=0x08000000,
                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        with open(tmp, "rb") as fh:
            data = fh.read()
        try:
            os.remove(tmp)
        except Exception:
            pass
        return data
    except Exception as second:
        raise RuntimeError("urllib: %r | powershell: %r" % (err, second))


def _fetch_latest():
    """أحدث نسخة من GitHub. بيجرّب الـ API الأول (مفيش كاش CDN بتاع raw اللي بيستنى ~5 دقايق)،
    ولو فشل بيرجع لرابط raw. بيرجّع (bytes, "api" | "raw")."""
    import re as _re
    m = _re.match(r"https://raw\.githubusercontent\.com/([^/]+)/([^/]+)/([^/]+)/(.+)$", UPDATE_URL)
    if m:
        u, r, br, path = m.groups()
        try:
            return _http_get("https://api.github.com/repos/%s/%s/contents/%s?ref=%s&t=%d" % (u, r, path, br, int(time.time())),
                             accept="application/vnd.github.raw"), "api"
        except Exception:
            pass
    return _http_get(UPDATE_URL + "?t=" + str(int(time.time()))), "raw"


def _upd_note(msg):
    """بيسجّل في update_log.txt جنب الكود (آخر 40 سطر)."""
    try:
        me = os.path.abspath(sys.argv[0])
        path = os.path.join(os.path.dirname(me), "update_log.txt")
        try:
            with open(path, "r", encoding="utf-8") as f:
                old = f.read().splitlines()[-39:]
        except Exception:
            old = []
        old.append(time.strftime("%Y-%m-%d %H:%M:%S") + "  " + msg)
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(old) + "\n")
    except Exception:
        pass


def _update_worker(state):
    """بيشتغل في thread: بيفحص وينزّل ويستبدل الملف، وبيحط المرحلة في state["phase"]:
    checking -> uptodate | found -> updated | error. إعادة التشغيل بتتعمل بعد كده من _auto_update."""
    me = os.path.abspath(sys.argv[0])
    try:
        if not os.path.isfile(me):
            state["phase"] = "error"
            return _upd_note("مش لاقي الملف: " + me)
        new, src = _fetch_latest()
        if len(new) < 1000:
            state["phase"] = "error"
            return _upd_note("الملف النازل صغير ومريب (%d bytes) من %s" % (len(new), src))
        with open(me, "rb") as f:
            cur = f.read()
        import hashlib
        hn = hashlib.sha1(new.replace(b"\r\n", b"\n")).hexdigest()[:8]
        hc = hashlib.sha1(cur.replace(b"\r\n", b"\n")).hexdigest()[:8]
        info = "GitHub[%s]=%s %dB | المحلي=%s %dB | %s" % (src, hn, len(new), hc, len(cur), os.path.basename(me))
        if hn == hc:
            state["phase"] = "uptodate"
            return _upd_note("مفيش تحديث - نفس النسخة | " + info)
        _upd_note("فيه نسخة مختلفة على GitHub | " + info)
        compile(new, "update_check", "exec")             # يتأكد إن الكود سليم قبل ما يستبدل
        state["phase"] = "found"
        if state.get("cancel"):
            return _upd_note("فيه تحديث بس اتلغى من شاشة التحميل")
        tmp = me + ".new"
        with open(tmp, "wb") as f:
            f.write(new)
        try:
            os.replace(me, me + ".bak")                  # نسخة احتياطية من القديم
        except Exception:
            pass
        os.replace(tmp, me)
        _upd_note("اتحدّث بنجاح (%d bytes)" % len(new))
        state["phase"] = "updated"
    except Exception as e:
        state["phase"] = "error"
        _upd_note("فشل: %r" % (e,))


def _mix(c1, c2, k):
    k = max(0.0, min(1.0, k))
    a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02x%02x%02x" % tuple(int(a[i] + (b[i] - a[i]) * k) for i in range(3))


def _ease_out(x):
    x = max(0.0, min(1.0, x))
    return 1 - (1 - x) ** 3


def _ease_back(x):
    x = max(0.0, min(1.0, x))
    return 1 + 2.70158 * (x - 1) ** 3 + 1.70158 * (x - 1) ** 2


def _poly_prog(pts, p):
    """نقط الخط لحد نسبة p من طوله (للرسم التدريجي لعلامة الصح)."""
    import math
    segs = [math.dist(pts[i], pts[i + 1]) for i in range(len(pts) - 1)]
    left, out = max(0.0, min(1.0, p)) * sum(segs), [pts[0]]
    for i, ln in enumerate(segs):
        if left >= ln:
            out.append(pts[i + 1])
            left -= ln
        else:
            k = left / ln if ln else 0
            out.append((pts[i][0] + (pts[i + 1][0] - pts[i][0]) * k, pts[i][1] + (pts[i + 1][1] - pts[i][1]) * k))
            break
    return out


def _show_splash(state):
    """شاشة بداية بأنيميشن: بتفحص التحديث وبتظهر النتيجة (محدّث / فيه تحديث اتنزل / مفيش نت). كليك أو Esc = تخطّي."""
    try:
        import tkinter as tk
        root = tk.Tk()
    except Exception:
        return
    import math
    W, H, CX, CY, R = 480, 300, 240, 120, 38
    BG, EDGE, TRACK = "#0b1020", "#232a4a", "#1a2144"
    BLUE, PURPLE, CYAN, GREEN, AMBER = "#4f8cff", "#8b5cf6", "#22d3ee", "#22c55e", "#f59e0b"
    TXT, MUTED = "#f2f5ff", "#8e99c0"
    PX0, PX1, PY = 70, W - 70, 274
    HOLD = {"uptodate": 0.8, "updated": 1.6, "error": 1.4}
    try:
        root.overrideredirect(True)
        try:
            root.attributes("-topmost", True)
            root.attributes("-alpha", 0.0)
        except Exception:
            pass
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        root.geometry("%dx%d+%d+%d" % (W, H, (sw - W) // 2, max(0, (sh - H) // 2 - 40)))
        root.configure(bg=BG)
        cv = tk.Canvas(root, width=W, height=H, bg=BG, highlightthickness=0, bd=0)
        cv.pack()
        for i in range(0, 160, 2):                                        # تدرّج خفيف من فوق
            cv.create_rectangle(1, i, W - 1, i + 2, fill=_mix("#1b2350", BG, i / 160.0), outline="")
        for i in range(48):                                               # شريط ألوان رفيع فوق
            k = i / 47.0
            col = _mix(BLUE, PURPLE, k * 2) if k < 0.5 else _mix(PURPLE, CYAN, (k - 0.5) * 2)
            cv.create_rectangle(i * W / 48.0, 0, (i + 1) * W / 48.0 + 1, 3, fill=col, outline="")
        cv.create_rectangle(0, 0, W - 1, H - 1, outline=EDGE, width=1)
        rings = [cv.create_oval(CX - R - k * 8, CY - R - k * 8, CX + R + k * 8, CY + R + k * 8, outline=BG, width=2) for k in range(1, 6)]
        cv.create_oval(CX - R, CY - R, CX + R, CY + R, outline=TRACK, width=6)
        arcs = [cv.create_arc(CX - R + o, CY - R + o, CX + R - o, CY + R - o, start=0, extent=90, style="arc", outline=c, width=w)
                for o, c, w in ((0, BLUE, 6), (11, PURPLE, 4), (19, CYAN, 3))]
        circle = cv.create_oval(CX, CY, CX, CY, fill=GREEN, outline="", state="hidden")
        ripple = cv.create_oval(CX, CY, CX, CY, outline=GREEN, width=2, state="hidden")
        icon = cv.create_line(CX, CY, CX, CY, fill="#ffffff", width=6, capstyle="round", joinstyle="round", state="hidden")
        dot = cv.create_oval(CX, CY, CX, CY, fill="#ffffff", outline="", state="hidden")
        cv.create_text(CX, 200, text="NCE Alarm Monitor", fill=TXT, font=("Segoe UI", 17, "bold"))
        main_t = cv.create_text(CX, 232, text="", fill=MUTED, font=("Segoe UI", 11, "bold"))
        sub_t = cv.create_text(CX, 254, text="", fill=MUTED, font=("Segoe UI", 9))
        cv.create_rectangle(PX0, PY, PX1, PY + 4, fill="#161c3a", outline="")
        bar = cv.create_rectangle(PX0, PY, PX0, PY + 4, fill=BLUE, outline="")
    except Exception:
        try:
            root.destroy()
        except Exception:
            pass
        return

    t0 = time.time()
    S = {"disp": "checking", "since": 0.0, "res_t": None, "out": None, "base": None, "txt_t": 0.0}

    def skip(_e=None):
        state["cancel"] = True
        if S["out"] is None:
            S["out"] = time.time() - t0

    root.bind("<Button-1>", skip)
    root.bind("<Escape>", skip)

    def put(t, main, sub, col):
        if S["base"] != main:
            S["base"], S["txt_t"] = main, t
        k = (t - S["txt_t"]) / 0.3
        cv.itemconfig(main_t, text=main, fill=_mix(BG, col, k))
        cv.itemconfig(sub_t, text=sub, fill=_mix(BG, MUTED, k))

    def frame():
        t = time.time() - t0
        try:
            if S["out"] is None:
                a = min(1.0, t / 0.35)
            else:
                a = max(0.0, 1.0 - (t - S["out"]) / 0.25)
                if a <= 0.0:
                    root.destroy()
                    return
            try:
                root.attributes("-alpha", a)
            except Exception:
                pass
            ph = state["phase"]
            if S["res_t"] is None and ph != S["disp"] and t - S["since"] >= (1.0 if S["disp"] == "checking" else 0.8):
                if ph == "updated" and S["disp"] == "checking":          # يعرض "New version found" لحظة قبل "Update installed"
                    ph = "found"
                S["disp"], S["since"] = ph, t
                if ph in HOLD:
                    S["res_t"] = t
            pulse = 0.5 + 0.5 * math.sin(t * 3.0)
            if S["res_t"] is None:                                         # ----- شغّال: سبينر + شيمر
                for i, (spd, base, amp, ph0) in enumerate(((300, 90, 60, 0.0), (-220, 70, 40, 1.0), (160, 50, 30, 2.0))):
                    cv.itemconfig(arcs[i], start=(t * spd + ph0 * 70) % 360, extent=max(20, base + amp * math.sin(t * (2.2 - i * 0.4) + ph0)))
                for k, rg in enumerate(rings):
                    cv.itemconfig(rg, outline=_mix(BG, BLUE if k % 2 == 0 else PURPLE, 0.30 * (1 - k / 5.0) * (0.4 + 0.6 * pulse)))
                pos = (t * 0.8) % 1.0
                pos = pos * pos * (3 - 2 * pos)
                x0 = PX0 - 140 + pos * (PX1 - PX0 + 140)
                cv.coords(bar, max(PX0, x0), PY, min(PX1, x0 + 140), PY + 4)
                cv.itemconfig(bar, fill=_mix(BLUE, CYAN, pos))
                if S["disp"] == "found":
                    put(t, "New version found", "Installing update" + "." * (int(t * 3) % 4), TXT)
                elif t > 8:
                    put(t, "Still checking" + "." * (int(t * 3) % 4), "Slow connection - press Esc to skip", TXT)
                else:
                    put(t, "Checking for updates" + "." * (int(t * 3) % 4), "Connecting to GitHub", TXT)
            else:                                                          # ----- النتيجة
                rt = t - S["res_t"]
                col = GREEN if S["disp"] != "error" else AMBER
                for i in arcs:
                    cv.itemconfig(i, state="hidden")
                r = R * _ease_back(rt / 0.45)
                cv.coords(circle, CX - r, CY - r, CX + r, CY + r)
                cv.itemconfig(circle, fill=col, state="normal")
                for k, rg in enumerate(rings):
                    cv.itemconfig(rg, outline=_mix(BG, col, 0.30 * (1 - k / 5.0) * min(1.0, rt / 0.4)))
                if rt < 0.8:
                    rr = R + 40 * _ease_out(rt / 0.8)
                    cv.coords(ripple, CX - rr, CY - rr, CX + rr, CY + rr)
                    cv.itemconfig(ripple, outline=_mix(col, BG, rt / 0.8), state="normal")
                else:
                    cv.itemconfig(ripple, state="hidden")
                if S["disp"] == "error":
                    p = _ease_out((rt - 0.15) / 0.35)
                    cv.coords(icon, CX, CY - 0.42 * R, CX, CY - 0.42 * R + 0.5 * R * p)
                    cv.itemconfig(icon, state="normal")
                    d = 3.5 * p
                    cv.coords(dot, CX - d, CY + 0.36 * R - d, CX + d, CY + 0.36 * R + d)
                    cv.itemconfig(dot, state="normal")
                else:
                    pts = [(CX - 0.38 * R, CY + 0.02 * R), (CX - 0.10 * R, CY + 0.30 * R), (CX + 0.40 * R, CY - 0.28 * R)]
                    line = _poly_prog(pts, (rt - 0.2) / 0.4)
                    if len(line) >= 2:
                        cv.coords(icon, *[c for p in line for c in p])
                        cv.itemconfig(icon, state="normal")
                f = _ease_out(rt / 0.5)
                cv.coords(bar, PX0, PY, PX0 + (PX1 - PX0) * f, PY + 4)
                cv.itemconfig(bar, fill=col)
                if S["disp"] == "uptodate":
                    put(t, "You’re up to date", "You have the latest version", TXT)
                elif S["disp"] == "updated":
                    put(t, "Update installed", "Restarting…", TXT)
                else:
                    put(t, "Couldn’t check for updates", "Continuing with the current version", AMBER)
                if rt >= 0.6 + HOLD[S["disp"]] and S["out"] is None:
                    S["out"] = t
        except Exception as e:
            _upd_note("splash error: %r" % (e,))
            try:
                root.destroy()
            except Exception:
                pass
            return
        root.after(16, frame)

    try:
        root.focus_force()
    except Exception:
        pass
    root.after(0, frame)
    try:
        root.mainloop()
    finally:
        try:
            root.destroy()
        except Exception:
            pass


def _auto_update():
    """بيفحص GitHub (مع شاشة splash متحركة) ولو فيه نسخة أحدث بينزّلها ويعيد التشغيل. أي فشل بيتجاهله."""
    if not AUTO_UPDATE:
        return _upd_note("AUTO_UPDATE = False")
    if "USERNAME" in UPDATE_URL:
        return _upd_note("UPDATE_URL لسه فيه USERNAME")
    if os.environ.get("NCE_JUST_UPDATED") == "1":
        return _upd_note("اتحدّث دلوقتي وأعاد التشغيل")
    if "--no-update" in sys.argv or os.path.exists(os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), "no_update.txt")):
        return _upd_note("التحديث متوقف (no_update.txt أو --no-update) - نسختك المحلية متتغيرش")
    state = {"phase": "checking", "cancel": False}
    th = threading.Thread(target=_update_worker, args=(state,), daemon=True)
    th.start()
    if SPLASH and "--no-splash" not in sys.argv:
        try:
            _show_splash(state)
        except Exception as e:
            _upd_note("splash فشل: %r" % (e,))
    if not state["cancel"] or state["phase"] == "updated":
        th.join(60)
    if state["phase"] == "updated":
        try:
            subprocess.Popen([sys.executable, os.path.abspath(sys.argv[0])] + sys.argv[1:],
                             env=dict(os.environ, NCE_JUST_UPDATED="1"))
        except Exception as e:
            return _upd_note("اتحدّث بس إعادة التشغيل فشلت: %r" % (e,))
        sys.exit(0)


_auto_update()

# ===================== الإعدادات =====================
DEBUGGER_ADDRESS = "127.0.0.1:9222"   # بورت الكروم
ALERT_AFTER_MINUTES = 5               # لازم يفضل واقع كام دقيقة عشان يدخل القايمة (واللي بعدها الرسالة + الزمارة)
STARTUP_WINDOW_SECONDS = 120         # اول فتحة للتول: الدقيقتين الاوائل أي حاجة تظهر بتتعد من وقت وقوعها الفعلي (Last Occurred) مش من وقت ما التول شافها،
                                      # فاللي واقع من اكتر من ALERT_AFTER_MINUTES بيدخل القايمة على طول حتى لو الصفحة لسه بتحمّل وصفوفها ظهرت على دفعات
RECOVER_CONFIRM_MINUTES = 5           # لازم يفضل غايب كام دقيقة عشان يتحول اخضر (بيمنع الـ flapping)
FLAP_HOLD = False                     # False = كل Down وكل Up بيتبعتوا دايما (من غير منع الفلاب)
FLAP_LIMIT = 2                        # لو نفس الـ FTTS/LR وقع (واتبعتله Down) المرة دي عدد المرات ده: الـ Up بيتوقف والتمب الواقعة بتفضل
FLAP_QUIET_MINUTES = 60               # لازم يفضل مش واقع الوقت ده (من غير ما يقع تاني) عشان يتبعت الـ Up ويتصفر العداد
CHECK_EVERY_SECONDS = 15              # كل قد ايه يفحص
PAGE_WATCH = True                      # بيراقب صفحات المونيتور: لو صفحة اتقفلت / علقت / خرجت من NCE بتظهر رسالة بإسمها
PAGE_FAIL_SCANS = 3                   # الصفحة لو فشلت القراية العدد ده من الفحوصات ورا بعض = علقت
PAGE_REMIND_MINUTES = 10              # لو المشكلة لسه موجودة يفكّرك كل كام دقيقة (0 = مرة واحدة بس)
API_READ = True                       # بيقرا كل الـ alarms من سيرفر NCE نفسه (REST) بدل شكل الصفحة؛ لو فشل بيرجع يقرا الصفوف الظاهرة
API_MAX_ROWS = 3000
HOLD_FOR_DIRECTION = False           # True = الـ Down بيستنى لحد ما الهاب/MTX يتلاقى. False = بيتعمل على طول والجزء الناقص بيتسيب فاضي
UTIL_ENABLED = True                   # بيجيب الـ Utilization بالـ SSH (واحدة واحدة) ويحطه في تمب الـ Down
SSH_LOGIN_WAIT = 120                 # ثواني نستنى فيها النود يرد بالبرومبت بعد فتح الجلسة (النودز البطيئة / TACACS بيتأخر). كان 40
SSH_CMD_TIMEOUT = 240                # اقصى وقت لتنفيذ امر واحد على النود (النودز البطيئة في الـ include). كان بيقفل بعد 30 ثانية
UTIL_LEAD_MINUTES = 1                 # بيبدأ يجيبه قبل ما الـ alarm يبقى احمر بالمدة دي (يعني عند دقيقة 4 لو ALERT_AFTER_MINUTES = 5)
FULL_PAGE_READ = False                 # False = بيقرا الصفوف الظاهرة في الصفحة بس (صغّر الصفحة عشان كل الصفوف تظهر)
FULL_SCAN_EVERY_SECONDS = 30          # كل قد ايه يفحص الذاكرة (الفحص بياخد ثواني قليلة؛ الصفوف الظاهرة بتتقرا كل فحص عادي)
GROUP_MIN = 3                         # 3 LR او اكتر تحت نفس الهاب (في اي وقت وقعوا) = بيتجمعوا في صف واحد (من غير تمب)
GROUP_WINDOW_SECONDS = 60             # (مش مستخدم دلوقتي: التجميع بقى بالهاب بس من غير وقت)
TIP_MAX_LINES = 30                    # اقصى عدد LR بيظهروا في النافذة اللي بتظهر لما تحط الماوس على الصف
TUNNEL_ALERTS = True                  # tunnel واقع بين الهاب والـ MTX (من غير FTTS/LR واقعين): بيظهر في القايمة + الزمارة بس، من غير تمب

# أسماء الألارم المطلوبة (فاضية = كل الألارم الظاهرة في الـ view)
ALARM_NAMES = ["Link Down"]

# لازم الصف يحتوي على واحدة من دول:
#   FTTS: بيتحسب في اي مكان.   LR: لازم يجي بعدها رقم (LR356 مثلا)
KEYWORDS = [
    r"FTTS",
    r"LR\d",
]

# لو الصفحة بتفتح بس مش عاوز يقرا كل التابات، حط جزء من اللينك هنا (اختياري)
TAB_URL_CONTAINS = ""

# الصفحة اللي يفتحها اول مرة (اختياري)
NCE_URL = "https://10.21.120.43:31943/eviewwebsite/index.html?nceapp=Common_Alarm#path=/fmAlarmApp/fmAlarmView&_t=1792843660"

# فولدر خاص بالبرنامج بس (مش بيلمس الكروم العادي بتاعك)
PROFILE_DIR = os.path.join(os.path.expanduser("~"), "chrome_nce_profile")

CHROME_PATHS = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expanduser(r"~\AppData\Local\Google\Chrome\Application\chrome.exe"),
]

ALERTS_ON = True          # الجرس: يشغّل/يوقف الزمارة والرسالة (الـ Slack بيفضل شغال)
# --- شكل سويتش Auto/Manual (عدّل الأرقام دي بس) ---
SWITCH_W, SWITCH_H = 34, 16          # حجم المستطيل (عرض، ارتفاع)
SWITCH_KNOB = 12                     # قطر الدايرة
SWITCH_GAP_RIGHT = 16                # المسافة بين السويتش والعدادات (زوّدها = السويتش يروح شمال)
SWITCH_OFF, SWITCH_ON, SWITCH_KNOB_OFF = "#56627F", "#00B84A", "#C5CEDF"   # لون Manual / Auto / دايرة Manual
WIDGET_WIDTH = 540        # عرض البوكس الجانبي
LIST_MAX_HEIGHT = 430     # اقصى ارتفاع للقايمة في البوكس (بالبكسل)؛ لو الصفوف اكتر بتنزل بالسكرول (ماوس)
POPUP_LIST_MAX = 400      # نفس الفكرة لرسالة التنبيه المنبثقة
BOTTOM_MARGIN = 60        # مسافة امان من تحت الشاشة (شريط المهام)
# اسماء الهابات: الكود بيعرف الكود (H1999) من الصف، وانت تحط اسمه هنا (زي ابو كبير)
HUB_NAMES = {
    # "H1999": "Sheraton",
    # "H5188": "Abu Kabir",
}

# Slack: حط Incoming Webhook URL بتاعك هنا (من Slack > Apps > Incoming Webhooks)
SLACK_WEBHOOK_URL = ""    # بيتقري من credentials.json (slack_webhook_url) عشان مايترفعش على GitHub
SLACK_ENABLED = True       # False = مش هيبعت، بس هيكتب الريبورت في الـ log

BUBBLE_SIZE = 50          # حجم العلامة الصغيرة بعد الـ minimize
ANIM_MS = 13              # سرعة الحركة (ملي ثانية للفريم)

# مراقب الـ LR Flapping (اكتر من FLAPMON_MIN_LRS من الـ LR وقعوا في نفس الوقت = ريبورت بيطلع في الـ cmd)
FLAPMON_ENABLED = True
FLAPMON_URL = ("https://10.21.120.43:31943/eviewwebsite/index.html?nceapp=Common_Alarm"
               "#path=/fmAlarmApp/fmAlarmView&_t=1792930687")   # صفحة الـ alarms بتاعة الـ flapping (بتتفتح في تاب خلفي في نفس الكروم)
FLAPMON_CHECK_SECONDS = 30
FLAPMON_SETTLE_SECONDS = 60           # لما يلاقي فلاب يستنى لحد ما يهدى (مفيش لينكات جديدة 60 ثانية) وبعدين يبعت ريبورت واحد بالعدد النهائي
FLAPMON_MAX_WAIT_SECONDS = 300        # لو الفلاب مكمّل اكتر من كده يبعت اللي اتجمع لحد دلوقتي ومايفضلش مستني
FLAPMON_REREPORT_RATIO = 1.25         # بعد ما الريبورت يتبعت: ريبورت جديد لنفس الفلاب بس لو العدد زاد 25%+ (موجة تانية)
FLAPMON_MIN_LRS = 20                  # اكتر من العدد ده من الـ LR
FLAPMON_WINDOW_SECONDS = 60           # كل اوقاتهم جوه نافذة 60 ثانية
FLAPMON_TIME_MODE = "last"            # "last" او "first" لو مفيش عمود Last Modified
FLAPMON_TIME_COLUMNS = ("last modified", "last occurred")
FLAPMON_POPUP = True                  # نافذة تنبيه + زمارة زي الداون (بتتحكم فيها الجرس)
FLAPMON_MAX_AGE_MINUTES = 15          # فلاب اقدم من كده (مثلا اللي في تاريخ الصفحة) مايطلعش تنبيه
FLAPMON_SAME_MTX_RATIO = 0.7          # لو نسبة الـ LR تحت نفس الـ MTX >= الرقم ده = "نفس الـ MTX" وإلا Different area
FLAPMON_SLACK = True                  # يبعت الريبورت على Slack كمان (الاساس: بيطلع في الـ cmd بس)
# ======================================================

FTTS_RATES = {   # من ملف FTTS_Inservice_Oct_W01-2026.xlsx (1509 سايت) - لو لينكاته rate واحد بيتكتب هو، ولو مختلفين بيتكتب الاتنين '1G / 10G' الا لو FTTS_LINK_RATES تعرف اللينك
    '0005': '1G', '0010': '1G', '0033': '1G', '0037': '1G',
    '0059': '1G', '0065': '1G', '0069': '1G', '0071': '1G',
    '0074': '1G', '0076': '1G', '0077': '1G', '0081': '1G',
    '0083': '1G / 10G', '0088': '10G', '0090': '1G', '0114': '1G',
    '0117': '1G', '0118': '10G', '0124': '1G', '0155': '1G',
    '0157': '1G', '0159': '1G', '0162': '1G', '0177': '10G',
    '0178': '1G', '0179': '1G', '0187': '1G', '0188': '1G',
    '0191': '1G', '0199': '1G', '0200': '1G', '0202': '1G',
    '0203': '1G', '0208': '1G', '0234': '10G', '0243': '1G',
    '0246': '1G', '0248': '1G', '0252': '1G', '0259': '1G',
    '0274': '1G', '0279': '1G', '0281': '1G', '0287': '1G',
    '0298': '1G', '0301': '1G', '0302': '1G', '0323': '1G',
    '0337': '1G', '0346': '1G', '0347': '1G', '0348': '1G',
    '0353': '1G', '0354': '1G', '0355': '1G', '0376': '1G',
    '0378': '1G', '0380': '10G', '0381': '10G', '0394': '1G',
    '0398': '1G', '0402': '1G', '0405': '10G', '0407': '1G',
    '0423': '1G', '0429': '1G', '0431': '1G', '0437': '1G',
    '0457': '1G', '0458': '1G', '0483': '1G', '0490': '1G',
    '0498': '1G', '0613': '1G', '0624': '1G', '0627': '1G',
    '0636': '1G', '0637': '1G', '0646': '1G', '0649': '1G',
    '0652': '1G', '0654': '1G', '0661': '1G', '0671': '1G',
    '0678': '1G', '0690': '1G', '0692': '1G', '0695': '1G',
    '0758': '1G', '0772': '1G', '0775': '1G', '0784': '1G',
    '1220': '1G', '1226': '1G', '1230': '1G', '1233': '1G',
    '1293': '1G', '1294': '1G', '1296': '1G', '1518': '1G',
    '1527': '1G', '1528': '1G', '1530': '1G', '1544': '1G',
    '1549': '1G', '1562': '1G', '1568': '1G', '1574': '1G',
    '1578': '1G', '1586': '1G', '1597': '1G', '1599': '1G',
    '1607': '1G', '1608': '1G', '1612': '1G', '1618': '1G',
    '1622': '1G', '1638': '1G', '1641': '1G', '1653': '1G',
    '1656': '1G', '1664': '1G', '1672': '1G', '1684': '1G',
    '1686': '1G', '1697': '1G', '1701': '1G', '1718': '1G',
    '1720': '1G', '1724': '1G', '1727': '1G', '1733': '1G',
    '1743': '1G', '1750': '1G', '1752': '1G', '1758': '1G',
    '1790': '1G', '1797': '1G', '1802': '1G', '1803': '10G',
    '1805': '1G', '1809': '1G', '1816': '1G', '1818': '1G',
    '1838': '1G', '1840': '1G', '1854': '1G', '1860': '1G',
    '1866': '1G', '1868': '1G', '1870': '10G', '1875': '10G',
    '1876': '1G', '1895': '1G', '1897': '1G', '1905': '1G',
    '1907': '1G', '1909': '1G', '1919': '1G', '1929': '1G',
    '1946': '1G', '1952': '1G', '1954': '1G', '1980': '1G',
    '1982': '10G', '1985': '1G', '1987': '1G', '1998': '1G',
    '2009': '1G', '2030': '1G', '2031': '1G', '2033': '1G',
    '2082': '1G', '2084': '1G', '2092': '1G', '2099': '1G',
    '2100': '1G', '2102': '1G', '2103': '10G', '2107': '10G',
    '2109': '1G', '2116': '1G', '2120': '10G', '2126': '1G',
    '2130': '1G', '2133': '1G', '2135': '1G', '2136': '1G',
    '2142': '1G', '2153': '1G', '2154': '1G', '2156': '1G',
    '2159': '1G', '2173': '1G', '2179': '1G', '2185': '1G',
    '2193': '1G', '2202': '1G', '2214': '1G', '2219': '1G',
    '2223': '1G', '2230': '1G', '2231': '10G', '2233': '1G',
    '2236': '1G', '2241': '1G', '2247': '1G', '2257': '1G',
    '2261': '1G', '2282': '10G', '2286': '1G', '2289': '1G',
    '2290': '1G', '2291': '10G', '2298': '1G', '2299': '1G',
    '2365': '1G', '2441': '1G', '2479': '1G', '2820': '10G',
    '2822': '1G', '2837': '1G', '2847': '10G', '2877': '1G',
    '3007': '1G', '3061': '1G', '3070': '1G', '3082': '10G',
    '3083': '1G', '3084': '1G', '3090': '1G', '3114': '1G',
    '3119': '10G', '3120': '1G', '3131': '1G', '3141': '1G',
    '3148': '1G', '3150': '1G', '3152': '1G', '3157': '1G',
    '3161': '1G', '3162': '1G', '3168': '10G', '3182': '1G',
    '3196': '10G', '3202': '1G', '3205': '1G', '3207': '1G',
    '3212': '1G', '3231': '1G', '3243': '1G', '3250': '1G',
    '3258': '1G', '3263': '1G', '3275': '1G', '3280': '1G',
    '3282': '1G', '3287': '1G', '3297': '1G', '3299': '1G',
    '3303': '1G', '3304': '1G', '3306': '1G', '3309': '1G',
    '3311': '1G', '3317': '1G', '3323': '1G', '3370': '1G',
    '3377': '1G', '3382': '1G', '3384': '1G', '3385': '10G',
    '3386': '1G', '3398': '1G', '3400': '1G', '3427': '1G',
    '3430': '1G', '3434': '10G', '3435': '1G', '3437': '1G',
    '3448': '1G', '3449': '1G', '3450': '1G', '3452': '1G',
    '3484': '1G', '3485': '1G', '3494': '1G', '3532': '1G',
    '3553': '1G', '3556': '1G', '3557': '1G', '3563': '1G',
    '3568': '1G', '3570': '1G', '3574': '1G', '3576': '1G',
    '3582': '1G', '3584': '1G', '3595': '1G', '3616': '1G',
    '3620': '10G', '3647': '1G', '3658': '1G', '3659': '1G',
    '3667': '1G', '3672': '1G', '3673': '1G', '3679': '1G',
    '3680': '10G', '3681': '1G', '3683': '1G', '3691': '1G',
    '3696': '1G', '3699': '1G', '3702': '1G', '3710': '1G',
    '3714': '1G', '3717': '1G', '3728': '1G', '3735': '1G',
    '3737': '1G', '3738': '1G', '3742': '10G', '3744': '1G',
    '3752': '1G', '3753': '1G', '3758': '1G', '3763': '1G',
    '3764': '10G', '3765': '1G', '3766': '1G', '3776': '1G',
    '3777': '1G', '3780': '1G', '3781': '1G', '3786': '1G',
    '3791': '1G', '3792': '1G', '3797': '1G', '3799': '1G',
    '3802': '10G', '3805': '1G', '3828': '1G', '3830': '1G',
    '3835': '1G', '3836': '1G', '3839': '1G', '3842': '1G',
    '3845': '1G', '3849': '1G', '3857': '1G', '3858': '1G',
    '3861': '1G', '3863': '1G', '3865': '1G', '3871': '10G',
    '3873': '1G', '3876': '1G', '3877': '1G', '3881': '1G',
    '3882': '1G', '3883': '1G', '3884': '1G', '3885': '1G',
    '3889': '1G', '3896': '1G', '4001': '1G', '4007': '1G',
    '4011': '10G', '4012': '1G', '4083': '1G', '4085': '1G',
    '4086': '1G', '4090': '1G', '4094': '1G', '4107': '10G',
    '4113': '10G', '4124': '1G', '4131': '1G', '4132': '10G',
    '4133': '10G', '4136': '1G', '4160': '1G', '4162': '1G',
    '4171': '1G', '4174': '1G', '4175': '1G', '4176': '1G',
    '4182': '1G', '4184': '1G', '4189': '1G', '4191': '1G',
    '4197': '10G', '4198': '1G', '4199': '1G', '4200': '10G',
    '4207': '1G', '4212': '10G', '4227': '1G', '4238': '1G',
    '4243': '1G', '4259': '1G', '4271': '1G', '4273': '1G',
    '4274': '1G', '4276': '1G', '4277': '1G', '4278': '10G',
    '4289': '1G', '4315': '1G', '4333': '1G', '4351': '1G',
    '4362': '1G', '4365': '1G', '4377': '1G', '4393': '10G',
    '4405': '1G', '4429': '1G', '4444': '10G', '4445': '10G',
    '4447': '1G', '4460': '1G', '4487': '1G', '4503': '1G',
    '4505': '1G', '4511': '1G', '4517': '1G', '4518': '1G',
    '4524': '10G', '4531': '1G', '4534': '1G', '4538': '1G',
    '4543': '1G', '4544': '1G', '4545': '1G', '4547': '1G',
    '4549': '1G', '4555': '10G', '4564': '1G', '4567': '1G',
    '4568': '1G', '4571': '1G', '4579': '1G', '4581': '1G',
    '4585': '1G', '4588': '1G', '4589': '1G', '4602': '1G',
    '4613': '1G', '4614': '1G', '4620': '1G', '4622': '1G',
    '4634': '1G', '4639': '1G', '4641': '1G', '4642': '1G',
    '4643': '1G', '4646': '1G', '4647': '1G', '4648': '1G',
    '4650': '1G', '4658': '1G', '4659': '1G', '4660': '1G',
    '4674': '10G', '4675': '1G', '4676': '1G', '4684': '1G',
    '4685': '1G', '4687': '1G', '4694': '10G', '4695': '10G',
    '4696': '1G', '4702': '1G', '4714': '1G', '4715': '1G',
    '4734': '1G', '4750': '1G', '4753': '1G', '4758': '1G',
    '4762': '1G', '4768': '1G', '4773': '1G', '4774': '1G',
    '4776': '1G', '4787': '1G', '4797': '1G', '4903': '1G',
    '4912': '1G', '4929': '1G', '4937': '1G', '4939': '1G',
    '4940': '1G', '4941': '1G', '4943': '10G', '4944': '1G',
    '4947': '1G / 10G', '4950': '1G', '4954': '1G', '4962': '1G',
    '4963': '10G', '4965': '1G', '4972': '1G', '4978': '1G',
    '4984': '1G', '4985': '1G', '4988': '1G', '4992': '1G',
    '4999': '10G', '5003': '1G', '5062': '1G', '5109': '1G',
    '5119': '1G', '5126': '1G', '5130': '1G', '5138': '1G',
    '5167': '1G', '5172': '1G', '5179': '1G', '5180': '1G',
    '5189': '1G', '5194': '10G', '5200': '1G', '5206': '1G',
    '5208': '1G', '5213': '1G', '5215': '1G', '5222': '1G',
    '5277': '1G', '5500': '1G', '5504': '1G', '5506': '10G',
    '5507': '1G', '5510': '1G', '5512': '10G', '5514': '1G',
    '5522': '1G', '5525': '1G', '5537': '1G', '5541': '1G',
    '5550': '1G', '5555': '1G', '5556': '1G', '5562': '1G',
    '5564': '1G', '5566': '10G', '5568': '1G', '5574': '1G',
    '5579': '1G', '5580': '10G', '5582': '1G', '5583': '1G',
    '5594': '1G', '5601': '1G', '5605': '1G', '5606': '1G',
    '5608': '1G', '5615': '1G', '5616': '1G', '5617': '1G',
    '5624': '1G', '5628': '1G', '5633': '1G', '5638': '10G',
    '5643': '1G', '5654': '1G', '5656': '1G', '5669': '1G / 10G',
    '5676': '1G', '5679': '1G', '5684': '10G', '5689': '1G',
    '5698': '1G', '5699': '1G', '5702': '1G', '5708': '1G',
    '5711': '1G', '5718': '1G', '5723': '1G', '5730': '1G / 10G',
    '5740': '1G', '5746': '1G', '5747': '10G', '5753': '1G',
    '5754': '1G', '5755': '1G', '5756': '1G', '5757': '1G',
    '5758': '1G', '5763': '1G', '5776': '1G', '5777': '1G',
    '5782': '1G', '5784': '1G', '5792': '1G', '5793': '1G',
    '5810': '10G', '5835': '1G', '5850': '1G', '5852': '1G',
    '5855': '1G', '5858': '1G', '5868': '1G', '5885': '1G',
    '5886': '1G', '5892': '1G', '5893': '1G', '5902': '1G',
    '5903': '1G', '5915': '1G', '5923': '1G', '5925': '1G',
    '5933': '1G', '5965': '1G', '5978': '1G', '5981': '1G',
    '5988': '1G', '5990': '1G', '5992': '1G', '6002': '1G',
    '6003': '1G', '6041': '1G', '6071': '1G', '6085': '1G',
    '6086': '1G', '6095': '1G', '6103': '1G', '6109': '1G',
    '6115': '1G', '6124': '1G', '6125': '1G', '6127': '1G',
    '6128': '1G', '6148': '1G', '6170': '1G', '6175': '1G',
    '6177': '1G', '6179': '1G', '6197': '1G', '6201': '1G',
    '6207': '1G', '6213': '1G', '6243': '1G', '6251': '1G',
    '6257': '1G', '6279': '1G', '6290': '10G', '6298': '1G',
    '6299': '1G', '6301': '1G', '6305': '1G', '6306': '1G',
    '6308': '1G', '6313': '1G', '6319': '1G', '6321': '1G',
    '6324': '1G', '6335': '10G', '6338': '1G', '6339': '1G',
    '6346': '10G', '6347': '1G', '6349': '1G', '6353': '1G',
    '6358': '1G', '6383': '1G', '6386': '1G', '6408': '1G',
    '6410': '1G', '6414': '1G', '6416': '1G', '6423': '1G',
    '6426': '1G', '6428': '1G', '6433': '1G', '6434': '1G',
    '6436': '1G', '6441': '1G', '6452': '1G', '6454': '1G',
    '6456': '1G', '6465': '1G', '6468': '1G', '6472': '1G',
    '6473': '1G', '6475': '1G', '6483': '1G', '6521': '1G',
    '6530': '1G', '6546': '1G', '6604': '1G', 'A0205': '1G',
    'A0206': '1G', 'A0289': '1G', 'A0290': '1G', 'A6381': '1G',
    'A6388': '1G', 'A6399': '1G', 'A6407': '1G', 'A6408': '1G',
    'A6410': '1G', 'A6456': '1G', 'A6501': '1G', 'A6504': '1G',
    'A6533': '10G', 'A6585': '1G', 'A6607': '1G', 'A6613': '1G',
    'A6631': '1G', 'A6651': '1G', 'A6657': '1G', 'A6683': '1G',
    'A6708': '10G', 'A6715': '1G', 'A6724': '1G', 'A6731': '1G',
    'A6733': '1G', 'A6761': '1G', 'A6763': '1G', 'A6764': '10G',
    'A6840': '1G', 'A6863': '1G', 'A6867': '1G', 'A6874': '1G',
    'A6877': '1G', 'A6922': '1G', 'A6928': '1G', 'A6936': '1G',
    'A6943': '1G', 'A6970': '1G', 'A6994': '1G', 'A7003': '1G',
    'A7012': '1G', 'A7030': '1G', 'A7049': '1G', 'A7302': '1G',
    'A7339': '1G', 'A7356': '1G', 'A7381': '1G', 'A9301': '1G',
    'D0119': '1G', 'D0142': '1G', 'D0165': '1G', 'D0173': '1G',
    'D0181': '1G', 'D0195': '1G', 'D0198': '1G', 'D0204': '1G',
    'D0217': '1G', 'D0222': '1G', 'D0282': '1G', 'D0398': '1G',
    'D0707': '1G', 'D1001': '1G', 'D1002': '1G', 'D1003': '1G',
    'D1004': '1G', 'D1072': '1G', 'D1086': '1G', 'D1137': '1G',
    'D1144': '1G', 'D1147': '1G', 'D1155': '1G', 'D1159': '1G',
    'D1179': '1G', 'D1200': '1G', 'D1260': '1G', 'D1507': '1G',
    'D1517': '1G', 'D1570': '1G', 'D1594': '1G', 'D1601': '1G',
    'D1614': '1G', 'D1990': '1G', 'D2030': '1G', 'D2031': '1G',
    'D2075': '1G', 'D2119': '1G', 'D2150': '1G', 'D2270': '1G',
    'D2320': '1G', 'D2342': '1G', 'D2356': '1G', 'D2363': '1G',
    'D2387': '1G', 'D2427': '1G', 'D2431': '1G', 'D2442': '1G',
    'D2458': '1G', 'D2470': '1G', 'D2485': '1G', 'D2486': '1G',
    'D2487': '1G', 'D2495': '1G', 'D2509': '1G', 'D2519': '1G',
    'D2521': '1G', 'D2539': '1G', 'D2631': '1G', 'D2656': '1G',
    'D2660': '1G', 'D2716': '1G', 'D2775': '1G', 'D2780': '1G',
    'D2784': '1G', 'D2816': '1G', 'D2825': '1G', 'D2826': '1G',
    'D2830': '1G', 'D2832': '1G', 'D2833': '1G', 'D2836': '1G',
    'D2848': '1G', 'D2856': '1G', 'D2893': '1G', 'D2925': '1G',
    'D3003': '1G', 'D3009': '1G', 'D3011': '1G', 'D3014': '1G',
    'D3015': '1G', 'D3022': '1G', 'D3029': '1G', 'D3036': '1G',
    'D3039': '1G', 'D3052': '1G', 'D3054': '1G', 'D3057': '1G',
    'D3062': '1G', 'D3069': '1G', 'D3073': '10G', 'D3075': '1G',
    'D3079': '1G', 'D3080': '1G', 'D3088': '1G', 'D3104': '1G',
    'D3105': '1G', 'D3110': '1G', 'D3111': '1G', 'D3112': '1G',
    'D3113': '1G', 'D3114': '1G', 'D3120': '1G', 'D3121': '10G',
    'D3122': '1G', 'D3134': '1G', 'D3143': '1G', 'D3162': '1G',
    'D3165': '1G', 'D3175': '1G', 'D3182': '1G', 'D3183': '1G',
    'D3191': '1G', 'D3194': '1G', 'D3210': '1G', 'D3215': '1G',
    'D3225': '1G', 'D3236': '1G', 'D3246': '1G', 'D3256': '1G',
    'D3259': '1G', 'D3271': '1G', 'D3287': '1G', 'D3291': '1G',
    'D3293': '1G', 'D3294': '1G', 'D3296': '1G', 'D3297': '1G',
    'D3300': '1G', 'D3303': '1G', 'D3324': '1G', 'D3328': '1G',
    'D3339': '10G', 'D3341': '1G', 'D3347': '1G', 'D3354': '1G',
    'D3371': '1G', 'D3372': '1G', 'D3373': '1G', 'D3382': '1G',
    'D3394': '1G', 'D3397': '1G', 'D3400': '1G', 'D3408': '10G',
    'D3410': '1G', 'D3413': '1G', 'D3416': '1G', 'D3422': '1G',
    'D3423': '10G', 'D3424': '1G', 'D3435': '1G', 'D3436': '1G',
    'D3455': '1G', 'D3462': '1G', 'D3465': '1G', 'D3470': '1G',
    'D3479': '1G', 'D3480': '1G', 'D3481': '1G', 'D3482': '1G',
    'D3506': '1G', 'D3517': '1G', 'D3528': '1G', 'D3529': '1G',
    'D3530': '1G', 'D3536': '1G', 'D3550': '1G', 'D3552': '1G',
    'D3555': '1G', 'D3558': '1G', 'D3566': '1G', 'D3575': '1G',
    'D3602': '1G', 'D3603': '1G', 'D3611': '1G', 'D3612': '1G',
    'D3615': '1G', 'D3621': '1G', 'D3643': '1G', 'D3644': '1G',
    'D3652': '1G', 'D3666': '1G', 'D3671': '1G', 'D3682': '1G',
    'D3702': '1G', 'D3716': '1G', 'D3719': '1G', 'D3721': '1G',
    'D3722': '1G', 'D3725': '1G', 'D3734': '1G', 'D3744': '1G',
    'D3747': '1G', 'D3752': '1G', 'D3753': '1G', 'D3756': '1G',
    'D3768': '1G', 'D3773': '1G', 'D3832': '1G', 'D3861': '1G',
    'D3863': '1G', 'D3869': '1G', 'D3882': '1G', 'D3897': '1G',
    'D3900': '1G', 'D3905': '1G', 'D3920': '1G', 'D3936': '1G',
    'D3950': '1G', 'D3981': '1G', 'D4005': '1G', 'D4024': '1G',
    'D4031': '1G', 'D4059': '1G', 'D4064': '1G / 10G', 'D4079': '1G',
    'D4087': '1G', 'D4096': '1G', 'D4121': '1G', 'D4139': '1G',
    'D4144': '1G', 'D4145': '1G', 'D4154': '1G', 'D4156': '1G',
    'D4158': '1G', 'D4176': '1G', 'D4180': '1G', 'D4202': '1G',
    'D4229': '1G', 'D4234': '1G', 'D4235': '1G', 'D4248': '1G',
    'D4253': '1G', 'D4280': '1G', 'D4290': '1G', 'D4432': '1G',
    'D4672': '10G', 'D4789': '1G', 'D5060': '1G', 'D5122': '1G',
    'D5133': '1G', 'D5211': '1G', 'D5522': '1G', 'D5526': '1G',
    'D5532': '1G', 'D5558': '1G', 'D5588': '1G', 'D5601': '1G',
    'D6010': '1G', 'D6015': '1G', 'D6016': '1G', 'D6030': '1G',
    'D6190': '1G', 'D6276': '1G', 'D6278': '1G', 'D6290': '1G',
    'D6292': '1G', 'D6317': '1G', 'D6326': '1G', 'D6328': '1G',
    'D6366': '1G', 'D6372': '1G', 'D6374': '1G', 'D6622': '1G',
    'D6644': '1G', 'D6703': '1G', 'D6710': '1G', 'D6785': '1G',
    'D6840': '1G', 'D6855': '1G', 'D7001': '1G', 'D7007': '1G',
    'D7015': '1G', 'D7016': '1G', 'D7020': '1G', 'D7024': '1G',
    'D7036': '1G', 'D7046': '1G', 'D7054': '1G', 'D7060': '1G',
    'D7062': '1G', 'D7064': '1G', 'D7065': '1G', 'D7066': '1G',
    'D7074': '1G', 'D7082': '1G', 'D7094': '1G', 'D7120': '1G',
    'D7127': '1G', 'D7213': '1G', 'D7233': '1G', 'D7234': '1G',
    'D7244': '1G', 'D7279': '1G', 'D7310': '1G', 'D7358': '1G',
    'D7402': '1G', 'D7411': '1G', 'D7414': '1G', 'D7416': '1G',
    'D7528': '1G', 'D7561': '1G', 'D7633': '1G', 'D7658': '1G',
    'D7665': '1G', 'D7675': '1G', 'D7676': '1G', 'D7687': '1G',
    'D7696': '1G', 'D7708': '1G', 'D7758': '1G', 'D7775': '1G',
    'D7776': '1G', 'D7783': '1G', 'D7788': '1G', 'D7790': '1G',
    'D7794': '1G', 'D7797': '1G', 'D7804': '1G', 'D7809': '1G',
    'D7831': '1G', 'D7833': '1G', 'D7838': '1G', 'D7845': '1G',
    'D7865': '1G', 'D7905': '1G', 'D7954': '10G', 'D7988': '1G',
    'D9912': '1G', 'H3204': '1G', 'H4040': '10G', 'H4194': '10G',
    'H4216': '1G', 'H4295': '1G', 'H4310': '1G', 'H4311': '1G',
    'H4403': '10G', 'H5067': '10G', 'H5229': '1G', 'H6500': '1G',
    'J0615': '1G', 'J1275': '1G', 'J1285': '1G', 'J2011': '1G',
    'J2050': '1G', 'J2060': '10G', 'J2069': '1G', 'J2085': '1G',
    'J2091': '1G', 'J2106': '1G', 'J2107': '1G', 'J2110': '1G',
    'J2114': '1G', 'J2124': '1G', 'J2159': '1G', 'J2166': '1G',
    'J2197': '1G', 'J2199': '1G', 'J2246': '1G', 'J2249': '1G',
    'J2250': '1G', 'J2678': '1G', 'J3038': '1G', 'J3567': '1G',
    'J3586': '1G', 'J3590': '1G', 'J3592': '1G', 'J3612': '1G',
    'J3616': '1G', 'J3633': '1G', 'J3635': '1G', 'J3655': '1G',
    'J3676': '1G', 'J3704': '1G', 'J3709': '1G', 'J3807': '1G',
    'J3905': '1G', 'J4456': '1G', 'J6273': '1G', 'K0507': '1G',
    'K0516': '1G', 'K0576': '1G', 'K0580': '1G', 'K2005': '1G',
    'K2008': '10G', 'K2042': '1G', 'K2056': '1G', 'K2071': '1G',
    'K2072': '1G', 'K2076': '1G', 'K2110': '1G', 'K2112': '1G',
    'K2115': '1G', 'K2129': '1G', 'K2138': '1G', 'K2144': '1G',
    'K2152': '1G', 'K2160': '1G', 'K2170': '10G', 'K2176': '1G',
    'K2206': '1G', 'K2207': '1G', 'K2244': '1G', 'K2249': '1G',
    'K2279': '1G', 'K2280': '1G', 'K2281': '1G', 'K2310': '1G',
    'K2312': '1G', 'K2319': '1G', 'K2332': '1G', 'K2342': '10G',
    'K2362': '1G', 'K2364': '1G', 'K2380': '1G', 'K2386': '1G',
    'K2404': '10G', 'K2406': '1G', 'K2428': '1G', 'K2443': '1G',
    'K2467': '1G', 'K2493': '1G', 'K2504': '1G', 'K2507': '1G',
    'K2513': '10G', 'K2516': '1G', 'K2539': '10G', 'K2568': '1G',
    'K2569': '1G', 'K2601': '1G', 'K2608': '1G', 'K2614': '1G',
    'K2683': '1G', 'K2688': '1G', 'K2913': '1G', 'K3007': '1G',
    'K3021': '1G', 'K3093': '1G', 'K3094': '1G', 'K3104': '1G',
    'K3113': '1G', 'K3132': '1G', 'K3142': '1G', 'K3143': '1G',
    'K3160': '1G', 'K3190': '1G', 'K3197': '1G', 'K3218': '1G',
    'K3223': '1G', 'K3229': '1G', 'K3233': '1G', 'K3252': '1G',
    'K3296': '1G', 'K3314': '1G', 'K3320': '1G', 'K3323': '1G',
    'K3326': '1G', 'K3354': '1G', 'K3362': '1G', 'K3377': '1G',
    'K3381': '1G', 'K3411': '1G', 'K3419': '10G', 'K3436': '1G',
    'K3455': '1G', 'K3477': '1G', 'K3493': '1G', 'K3516': '1G',
    'K3518': '1G', 'K3522': '1G', 'K3527': '1G', 'K3530': '1G',
    'K3534': '1G', 'K3546': '1G', 'K3602': '1G', 'K3643': '1G',
    'K3649': '1G', 'K3658': '1G', 'K3659': '1G', 'K3666': '1G',
    'K3723': '1G', 'K3733': '1G', 'K3738': '10G', 'K3828': '1G',
    'K3830': '1G', 'K3833': '1G', 'K3934': '1G', 'K3958': '1G',
    'K3981': '1G', 'K4003': '1G', 'K4012': '1G', 'K4018': '1G',
    'K4019': '10G', 'K4043': '1G', 'K4055': '10G', 'K4063': '1G',
    'K4087': '1G', 'K4089': '1G', 'K4102': '1G', 'K4111': '1G',
    'K4114': '1G', 'K4142': '1G', 'K4190': '1G', 'K4197': '1G',
    'K4202': '1G', 'K4239': '1G', 'K4250': '1G', 'K4255': '1G',
    'K4290': '1G', 'K4299': '1G', 'K4317': '1G', 'K4338': '1G',
    'K4352': '1G', 'K4354': '10G', 'K4355': '1G', 'K4366': '1G',
    'K4375': '1G', 'K4383': '1G', 'K4384': '1G', 'K4401': '1G',
    'K4429': '1G', 'K4524': '1G', 'K4538': '1G', 'K4545': '1G',
    'K4550': '1G', 'K4583': '1G', 'K4590': '1G', 'K4594': '1G',
    'K4778': '1G', 'K4903': '1G', 'K4939': '1G', 'K4965': '1G',
    'K5001': '1G', 'K5028': '1G', 'K5037': '1G', 'K5052': '1G',
    'K5098': '1G', 'K5149': '1G', 'K5157': '1G', 'K5183': '1G',
    'K5221': '1G', 'K5230': '1G', 'K5249': '1G', 'K5359': '1G',
    'K5369': '10G', 'K5402': '1G', 'K5404': '1G', 'K5449': '1G',
    'K5502': '10G', 'K5503': '1G', 'K5519': '1G', 'K5530': '1G',
    'K5577': '1G', 'K5606': '10G', 'K5610': '10G', 'K5614': '10G',
    'K5618': '10G', 'K5623': '10G', 'K5628': '10G', 'K5630': '10G',
    'K5633': '10G', 'K5651': '1G', 'K5734': '1G', 'K5738': '1G',
    'K5811': '1G', 'K6021': '1G', 'K6030': '1G', 'K6033': '1G',
    'K6048': '1G', 'K6074': '1G', 'K6091': '1G', 'K6092': '1G',
    'K6093': '1G', 'K6094': '1G', 'K6095': '1G', 'K6105': '1G',
    'K6106': '1G', 'K6231': '1G', 'K6233': '1G', 'K6337': '1G',
    'K6523': '1G', 'K6525': '1G', 'K6534': '1G', 'K6558': '1G',
    'K6573': '1G', 'K6596': '1G', 'K6602': '1G', 'K6611': '1G',
    'K7004': '1G', 'K8040': '1G', 'K8079': '1G', 'K9825': '1G',
    'K9827': '1G', 'K9917': '1G', 'N2038': '1G', 'P0067': '10G',
    'P0081': '1G', 'P0095': '1G', 'P0098': '1G', 'P0100': '1G',
    'P0101': '1G', 'P0102': '1G', 'P0103': '1G', 'P0134': '1G',
    'P0997': '1G', 'P0998': '1G', 'R2503': '1G', 'R2506': '1G',
    'R2507': '1G', 'R2509': '1G', 'R2510': '1G', 'R2514': '1G',
    'R2519': '1G', 'R2533': '1G', 'R2546': '1G', 'R2549': '1G',
    'R2589': '1G', 'R2597': '1G', 'R2684': '1G', 'R2832': '1G',
    'R2834': '1G', 'R2838': '1G', 'R2897': '1G', 'R3125': '1G',
    'R3135': '1G', 'R4003': '1G', 'R4027': '1G', 'R4037': '1G',
    'R4318': '1G', 'R5354': '1G', 'U0001': '1G', 'U0036': '1G',
    'U0061': '1G', 'U0166': '1G', 'U0192': '1G', 'U0702': '1G',
    'U0744': '1G', 'U1105': '1G', 'U1120': '1G', 'U1122': '1G',
    'U1186': '1G', 'U1190': '1G', 'U1211': '1G', 'U1224': '1G',
    'U2050': '1G', 'U2296': '1G', 'U3111': '1G', 'U3233': '1G',
    'U3263': '1G', 'U3397': '1G', 'U3455': '1G', 'U3575': '1G',
    'U3904': '1G', 'U3906': '1G', 'U3909': '1G', 'U3913': '1G',
    'U3914': '1G', 'U3943': '1G', 'U3945': '1G', 'U3966': '1G',
    'U3972': '1G', 'U3987': '1G', 'U3988': '1G', 'U3989': '1G',
    'U3998': '1G', 'U4004': '1G', 'U4010': '1G', 'U4014': '1G',
    'U4021': '1G', 'U4096': '1G', 'U4117': '1G', 'U4120': '1G',
    'U4244': '1G', 'U4271': '1G', 'U4293': '1G', 'U4380': '1G',
    'U4391': '1G', 'U4399': '1G', 'U4400': '1G', 'U4401': '1G',
    'U4403': '1G', 'U4405': '1G', 'U4410': '1G', 'U4411': '10G',
    'U4416': '1G', 'U4419': '1G', 'U4423': '1G', 'U4424': '1G',
    'U4425': '1G', 'U4429': '1G', 'U4434': '1G', 'U4439': '10G',
    'U4446': '1G', 'U4456': '1G', 'U4457': '1G', 'U4458': '1G',
    'U4459': '1G', 'U4465': '1G', 'U4477': '1G', 'U4478': '1G',
    'U4488': '1G', 'U4495': '1G', 'U4497': '1G', 'U4509': '1G',
    'U4510': '1G', 'U4515': '1G', 'U4516': '1G', 'U4517': '1G',
    'U4519': '1G', 'U4524': '1G', 'U4547': '1G', 'U4553': '1G',
    'U4555': '1G', 'U4556': '1G', 'U4569': '1G', 'U4574': '1G',
    'U4575': '1G', 'U4597': '1G', 'U4660': '1G', 'U4668': '1G',
    'U4674': '1G', 'U4700': '1G', 'U4702': '1G', 'U4706': '1G',
    'U4734': '1G', 'U4736': '1G', 'U4743': '1G', 'U4750': '1G',
    'U4752': '1G', 'U4764': '1G', 'U4811': '1G', 'U4820': '1G',
    'U4828': '1G', 'U4835': '1G', 'U4839': '1G', 'U4847': '1G',
    'U4856': '1G', 'U4885': '1G', 'U4897': '1G', 'U4900': '1G',
    'U4925': '1G', 'U4930': '1G', 'U4931': '1G', 'U4942': '1G',
    'U4945': '1G', 'U4946': '1G', 'U4954': '1G', 'U4958': '1G',
    'U4998': '1G', 'U5015': '1G', 'U5038': '1G', 'U5039': '1G',
    'U5062': '1G', 'U5070': '1G', 'U5080': '1G', 'U5091': '1G',
    'U5099': '1G', 'U5653': '1G', 'U6013': '1G', 'U6021': '1G',
    'U6037': '1G', 'U6039': '1G', 'U6048': '1G', 'U6103': '1G',
    'U6120': '1G', 'U6620': '1G', 'U8806': '1G', 'U9906': '1G',
    'U9933': '1G',
}

# السايتات اللي لينكاتها rates مختلفة ونقدر نفرقهم من اسم الـ alarm (D4064_2 = اللينك التاني): رقم اللينك -> rate
FTTS_LINK_RATES = {
    'D4064': {'1': '1G', '2': '10G'},
    '5730': {'1': '1G', '2': '10G'},
}

# ===== اسماء الهابات (متحولة من HUB_Names.xlsx). HUB_NAMES اللي فوق بتكسب لو الهاب مكتوب فيها =====
HUB_NAMES_DB = {   # من ملف HUB_Names.xlsx (339 هاب) - لو الهاب ليه اكتر من اسم بيختار hub_label واحد منهم
    'H0002': ['Zamalek', 'Dokki'],
    'H0011': ['HQ', 'POC13', '6thOctober1-poc2'],
    'H0015': ['NASR2', 'MansheitNASSER'],
    'H0042': ['MadinatElSALAM', 'MadinatElSalam-poc2', 'NOZHA3', 'MadinetElSalam', 'Mdnt', 'Madinat', 'Obour2', 'Sheraton'],
    'H0084': ['October', 'October1', 'Zayed', '6thOctober1-poc2'],
    'H0091': ['GIZA', 'Giza-poc2', 'Giza', 'Saftelaban', 'Dokki'],
    'H0110': ['Mohandessin-poc2', 'mohandessine', 'Mohandesien'],
    'H0161': ['QanaterKhayria', 'QnaterKhy', 'Qualiub', 'Qanater', 'ElKhanka-poc2', 'SabkElAhad'],
    'H0204': ['Nasr3', 'NasrCity3-poc2', 'Nasr', 'MOKKATAM', '1ST', 'NasrCity4-poc2'],
    'H0268': ['Shorook', 'SHROUK2PTT', 'SHROUK', 'Badrcity-ptt', 'Shorouk', 'ElShorouk', 'Shorouk-poc2', 'BadrCityPTT-poc2', 'BadrCity'],
    'H0289': ['POC13', 'Headquarters', 'HQ', 'HeadquartersMTX-poc2', 'HQ-PTN-POC13', 'HEADQUARTERSMTX', '6thOctober1-poc2', 'October2'],
    'H0345': ['SuperHub345', 'Ganoub-Elmostasmereen'],
    'H0386': ['DALLAH', 'Giza', 'Dallahtower-poc2'],
    'H0425': ['BabElLouk', 'BabLouk', 'Bab', 'BabElLouk-poc2', 'Dokki'],
    'H0433': ['Shoubra', 'SHOUBRA-poc2', 'Shobra'],
    'H0439': ['Haram'],
    'H0455': ['POC13', 'RMD', 'Ramadan MTX-poc2', 'RamadanMTX-poc2', 'RMDpoc13', 'RAMADAN-MTX'],
    'H0456': ['Nozha3', 'ElNozha3', 'ElNozha3-poc2', 'Nozha', 'ElNozha-poc2'],
    'H0460': ['Sharabia', 'Sharabia-poc2', 'El', 'SHARABIYA'],
    'H0479': ['NasrCity1', 'NasrCity1-poc2', 'NASR', 'Almaza', 'Abbassia'],
    'H0480': ['Almaza', 'Almaza-poc2', 'SHERATON'],
    'H0488': ['Helioples3-poc2', 'Heliopolis-Mw-001', 'Heliopolis', 'Helioples', 'Sheraton'],
    'H0494': ['Roda', 'Roda-poc2', 'Maadi2', 'BabElLouk'],
    'H0622': ['Supper', 'Super', 'BeverlyHills'],
    'H0665': ['15MAY', '15thMay-poc2', '15thMay'],
    'H0672': ['TEBEEN', 'ElTebeen', 'Mnsh'],
    'H0781': ['Aussem-poc2', 'Auseem', 'AUSSEM'],
    'H0798': ['ZHRPOC13', 'ZHR', 'ZahraaMTX-poc2', 'Zahraa', 'POC13'],
    'H0799': ['HELWAN', 'Helwaan', '15MAY'],
    'H1052': ['NOZHA2'],
    'H1106': ['Abbassia', 'ElMatarya', 'Elzawiaelhamra-poc2', 'ElZawya', 'El'],
    'H1256': ['Mariotia', 'Shabramnt', 'Haram'],
    'H1274': ['Maadi3', 'DALLAH'],
    'H1533': ['KOUBBA', 'Koubba-poc2', 'Abbassia'],
    'H1554': ['Bigam-poc2', 'BIGAM', 'SHARABIA', 'Begam-poc2'],
    'H1588': ['Kalag', 'ElKalag-poc2', 'El', 'El-Kalag'],
    'H1604': ['Ramsis2', 'Ramses2-poc2', 'Ramses-2', 'Imbaba', 'Abbassia'],
    'H1605': ['Maadi2', 'Maadi2-poc2', 'Maadi3', 'Giza', 'Maadi'],
    'H1639': ['Imbaba', 'Imbaba-poc2', 'IMBAABA-PTT'],
    'H1662': ['MAADI1', 'Maadi3', 'Maadi2'],
    'H1665': ['Remaya', 'ElRemaya-poc2', 'Mariotia', 'RYMAYA', 'POC4', 'Haram'],
    'H1713': ['Kalaa', 'ElKalaa-poc2'],
    'H1726': ['El Barageel-poc2', 'El Barageel', 'ElBarageel-poc2', 'Barageel', 'El', 'Boulaq El Dakrour-poc2', 'IMBABA', 'Giza'],
    'H1783': ['MansheitNASSER', 'Mnsht', 'MnshtNaser', 'MANSHIETNASSER-poc2'],
    'H1814': ['Nahda'],
    'H1824': ['OBOUR-2', 'Obour2', 'El Obour2-poc2'],
    'H1844': ['Boulaq-poc2', 'Abbassia', 'ABBASIYA', 'ABBASIA', 'ABBASIA-poc2', 'Elzawiaelhamra-poc2', 'Abbassia-poc2', 'Ramsis1', 'KOUBBA'],
    'H1880': ['El', 'El Khanka', 'ElKhanka', 'AlShomout', 'ElKhanka-poc2', 'Khanka', 'Obour', 'El-khanka', 'ShibinELQanater-poc2', 'Obour1'],
    'H1902': ['ElMatarya', 'El Materya-poc2', 'Matarya', 'AinShams'],
    'H1903': ['CAI5', 'SuperHub345', 'POC13'],
    'H1999': ['SHERATON', 'Nozha', 'Almaza'],
    'H2013': ['Awayed2', 'ElAwayed2-poc2', 'AWAYED'],
    'H2019': ['Dekhela'],
    'H2022': ['Dabaa'],
    'H2028': ['WadNatron', 'Wadi', 'WadiElNatron'],
    'H2040': ['6th-October-Resort-poc2', 'Agami', 'SidiKreer'],
    'H2053': ['SMOUHA'],
    'H2056': ['Gleem', 'SanStphno', 'San', 'AWAYED', 'Most', 'Sanstephano'],
    'H2151': ['Miami', 'SidiBishr', 'SidiBshr', 'Gleem', 'Miami-poc2', 'Awayed2'],
    'H2172': ['ElMax-poc2', 'ElMax', 'AgmiHnovil'],
    'H2178': ['AboKeer', 'Abo', 'SidiBshr'],
    'H2194': ['Auto', 'El', 'Karmouz', 'ElAmeria', 'ElHadra-poc2'],
    'H2211': ['Minshia'],
    'H2224': ['Karmouz-poc2', 'Karmouz', 'ElHadra-poc2'],
    'H2229': ['ElAwayed-poc2', 'Gleem', 'ElAwayed1', 'SidiBshr'],
    'H2238': ['ElHaramain', 'El'],
    'H2245': ['ElHadra-poc2', 'El', 'ElHadra', 'El Hadra', 'Auto'],
    'H2332': ['Abu', 'Abo', 'AboRawash', 'AbuRawash', 'AboRawsh'],
    'H2342': ['ElNaser', 'El'],
    'H2355': ['SidiAbdElRahaman', 'SidiAbdelrahman', 'SidiAbdElRahman-poc2', 'SidiAbdlRahman'],
    'H2382': ['Gofyrah-poc2', 'PTN', 'ElGofyrah', 'Foka-poc2'],
    'H3000': ['Qena', 'Qena-poc2', 'Deshna-poc2'],
    'H3001': ['Abu', 'AbuTig', 'Abo Tig-poc2', 'AboTeg'],
    'H3010': ['Qous', 'Qus-poc2'],
    'H3058': ['Abshway', 'Absheway-poc2'],
    'H3101': ['Qussier'],
    'H3134': ['Hurghada', 'Hurghada-poc2'],
    'H3143': ['SadAly'],
    'H3153': ['DierMawas', 'Dier', 'Dier-Mawas-poc2'],
    'H3155': ['Manfalout-poc2', 'Beni Mohamadiat-poc2', 'Manfalut-poc2', 'Manfaloute-poc2', 'Manfalout', 'Beni'],
    'H3156': ['Farshout', 'Farshout-poc2'],
    'H3193': ['AsyoutEast', 'Assuit', 'AssuiteEast', 'Asyout', 'Al-Fath-poc2', 'ElFathAss'],
    'H3198': ['Sohag', 'sohag-poc2'],
    'H3199': ['Minya', 'ElMinya-poc2', 'Samalout'],
    'H3204': ['AsyoutAirport'],
    'H3241': ['Akhmim', 'Akhmim-poc2'],
    'H3242': ['Tahta', 'Tahta-poc2'],
    'H3256': ['AsyoutWest', 'AssuiteW', 'Asyout-West', 'Asyout', 'AssuiteWest'],
    'H3322': ['safaga'],
    'H3376': ['Beba', 'Biba-poc2', 'Ihnasia-poc2'],
    'H3378': ['BeniMazar-poc2', 'BeniMazar', 'BaniMazar', 'Bani'],
    'H3379': ['Samalut-poc2', 'Samalout', 'Samalut'],
    'H3383': ['Deirut', 'Dairut', 'Dairut-poc2'],
    'H3443': ['Keft', 'QUS-poc2'],
    'H3444': ['ATN', 'Fayoum2'],
    'H3447': ['Armant', 'Armant-poc2'],
    'H3455': ['Saqolta-poc2', 'SAKOLTA'],
    'H3456': ['AbuTeshet', 'AboTeshet', 'AboTesht-poc2', 'Farshout-poc2'],
    'H3498': ['AbuQurqas', 'AboQurqas-poc2', 'AboQurqas', 'Qurqas'],
    'H3514': ['Shallatin'],
    'H3567': ['ElMaragha'],
    'H3585': ['Daraw-poc2', 'DRAW', 'DRAW-poc2'],
    'H3600': ['AboSimble2'],
    'H3614': ['Ihnasia', 'Ihnasia-poc2'],
    'H3665': ['Etsa', 'Etsa-poc2'],
    'H3677': ['Sinures'],
    'H3700': ['Toshka'],
    'H3748': ['Beni Mohamadiat-poc2', 'BaniMohamediat', 'BaniMohamdiat', 'Manfaloute-poc2', 'Beni'],
    'H3749': ['ElEqal-poc2', 'Tima-poc2', 'Eqal'],
    'H3750': ['ElMaabda'],
    'H3751': ['Ashmant', 'El Wasta-poc2'],
    'H3800': ['El', 'ELKharga', 'ALKHARGA'],
    'H3803': ['ELDAKHLA'],
    'H3804': ['WahatBAHARYIA'],
    'H3850': ['Siwa', 'Siwa-poc2'],
    'H3851': ['BS', 'POC13', 'BENISEUIF-poc2', 'BeniSuefMTX-poc2', 'AsyoutAirport'],
    'H3893': ['ELDekka', 'ElDekka-poc2'],
    'H4040': ['AinSokhna', 'AinSukhnaPort', 'Amigo'],
    'H4122': ['ElAmeria', 'SidiKreer', 'ElAmeria(Alex)-poc2', 'El Ameria'],
    'H4123': ['BorgAlarab-poc2', 'BorgElArab'],
    'H4129': ['Alameen', 'ElAlameen'],
    'H4130': ['Sidi', 'sidikreer', 'Ramsis', 'SidiKrer', 'RamsisAlX', 'Agami'],
    'H4139': ['KomHamada', 'Kom', 'Kom-Hamada', 'Tala'],
    'H4149': ['Portsaid-poc2', 'PortSaid', 'MubarakPortSaid-poc2', 'Port'],
    'H4155': ['Tanta1', 'Tanta', 'Tanta1-poc2', 'Shaboor-poc2'],
    'H4165': ['Itay-ElBaroud-MW', 'ItayBaroud'],
    'H4166': ['BaniSweif', 'banisuif', 'BENISEUIF-poc2'],
    'H4170': ['KafrELDwawar-poc2', 'KafrElDawar', 'KafrDawar', 'Abu', 'Kafr'],
    'H4178': ['KafrSaqr-poc2', 'Kafr', 'Kafraqr-poc2', 'KafrSaqr', 'PTN', 'AlQurein', 'AwladSaqr', 'DyarbNegm'],
    'H4179': ['Simbillawen', 'Simblawen', 'Damas', 'Simbillaw', 'Simblawin', 'KafrSaqr', 'DyarbNegm'],
    'H4180': ['Damietta', 'DamiettaPort', 'Dumyat-Port', 'DAMEITTA'],
    'H4185': ['Kafr', 'KafrSaad'],
    'H4186': ['Qutor', 'Al'],
    'H4192': ['Mahalla', 'ElMahalla-poc2', 'Mahala', 'El Mahalla', 'El', 'AGA-poc2'],
    'H4194': ['SuperHub'],
    'H4195': ['Dikirnis', 'DIKIRNIS-poc2', 'Dikirans-poc2', 'Bilqas'],
    'H4208': ['AboSultan', 'AbuSultan', 'ABOSULTAN-poc2'],
    'H4217': ['SidiHenaish'],
    'H4224': ['ZehourPortSAIED', 'Zhour'],
    'H4257': ['Rasheed', 'Edfina-poc2'],
    'H4283': ['Ismailia', 'Ismaillia', 'Ismailia-poc2'],
    'H4294': ['Ataqa2'],
    'H4295': ['Amigo'],
    'H4298': ['WadiElDome', 'Wadi'],
    'H4300': ['Zaafarana', 'LaVista', 'Zafarana'],
    'H4306': ['RasGhareb'],
    'H4310': ['RasShukair'],
    'H4311': ['Soco'],
    'H4325': ['LaVista'],
    'H4350': ['Mit', 'MitGhamr'],
    'H4352': ['Baltim'],
    'H4364': ['MinyaElQamh', 'Minya', 'MinyaElQamh-poc2', 'MinyaQamh', 'AbuHammad'],
    'H4375': ['ElHamul', 'A.Dshisha', 'ElHamul-poc2', 'Biyala', 'Gamasa', 'Deshisha'],
    'H4403': ['BadrVrginea'],
    'H4406': ['Matrouh-poc2', 'Matrouh', 'ElKasr', 'Matrouh2', 'Matrouh2-poc2', 'AlKasr-poc2'],
    'H4411': ['ElHammam', 'Ramsis', 'Marabella-poc2', 'Marbella'],
    'H4423': ['ElShammas'],
    'H4425': ['SediBarrany'],
    'H4426': ['SediBarrany'],
    'H4428': ['Saloum'],
    'H4512': ['El', 'EDFINA', 'Edfina-poc2', 'Rasheed'],
    'H4601': ['ShibinElKom-poc2', 'ShebinElQom', 'ShebinKom', 'Shibin'],
    'H4605': ['Bilqas', 'Al'],
    'H4612': ['Abu-ElMatamir', 'Abo', 'AbuMatamir', 'Matamir', 'ElNubariya'],
    'H4628': ['Zifta'],
    'H4681': ['Kfr', 'KafrElSheikh', 'KafrShekh', 'KfrElSheikh', 'KafrElSheikh-poc2', 'Kafr', 'KfrElSheik', 'Kafr El Sheikh'],
    'H4683': ['Banha-poc2', 'Banha', 'Sabk', 'MinyaElQamh', 'ShibinElKom-poc2', 'Ashmoun'],
    'H4703': ['Matarya-Delta', 'El Matariya'],
    'H4704': ['MinyetElNasr', 'Minyet', 'Minit Elnasr', 'AwladSaqr', 'Faraskur'],
    'H4712': ['ElSanta', 'Al', 'Elsanta', 'El Santa', 'El'],
    'H4749': ['El', 'ElTal-ElKebeer', 'ELTalELkebir-poc2', 'AbuHammad', 'AlQurein', 'Faqous'],
    'H4757': ['Mansora', 'MansouraWest', 'Mansoura-West', 'Mansoura'],
    'H4775': ['DamanhorW', 'Damanhour', 'West', 'DamanhourWest-poc2'],
    'H4795': ['ElBorollos'],
    'H4901': ['ShubraKhit', 'Shbrakhit'],
    'H4902': ['Basyoun', 'Basyoun-poc2'],
    'H4909': ['El', 'ElTodd'],
    'H4918': ['Bilbeis', 'BILBEIS-poc2', 'Bilbies', 'AbuHammad', 'MinyaElQamh'],
    'H4919': ['AboKebir', 'Abo Kebir', 'Abo', 'AboKebir-poc2', 'AbuHammad'],
    'H4927': ['Tala', 'Tala-poc2'],
    'H4934': ['Berket', 'BerketElSaba', 'El Santa'],
    'H4956': ['ElShohada', 'SHOHDAA', 'El', 'ElShohada-poc2', 'Shohada', 'ShebinElQom'],
    'H4964': ['Tanta', 'Tanta2', 'Tanta1'],
    'H4971': ['Ikhiwa', 'HUSSANYA', 'ElHussanya-poc2'],
    'H4973': ['HUSSANYA', 'KafrSaqr', 'El', 'ElHusseinya', 'ElHussanya-poc2', 'Ikhiwa'],
    'H4981': ['El', 'Manzalah', 'Manzalah-poc2', 'Matarya-Delta'],
    'H5001': ['October', '6th', 'October2', 'October5', 'HeadquartersMTX-poc2'],
    'H5002': ['RasSEDR', 'Ras'],
    'H5013': ['ELTUR'],
    'H5161': ['NUWEIBA'],
    'H5162': ['ELArish'],
    'H5182': ['RasELNaqab'],
    'H5204': ['Rafah'],
    'H5237': ['RasELNaqab'],
    'H5518': ['Faraskour', 'Farskur', 'Faraskur'],
    'H5539': ['Simbillawen'],
    'H5585': ['Sabk', 'SabkDahak', 'ElHamoulMonofeya', 'SabkElDahak', 'Ashmoun'],
    'H5590': ['Damas', 'DAMAS-poc2', 'Simbillawen', 'Damas(Delta)', 'PTN'],
    'H5634': ['Shaboor-poc2', 'Shaboor'],
    'H5652': ['Abu', 'Damanhour', 'DamanhourWest-poc2', 'Abo', 'DamanhourMW', 'Damanhour-West'],
    'H5713': ['SabkElAhad', 'Sabk'],
    'H5872': ['Biyala', 'Byiala', 'QUTOR'],
    'H5877': ['ElReyad', 'El'],
    'H5883': ['Disuq'],
    'H5910': ['El', 'ElDilingat'],
    'H5932': ['Byiala', 'Mit', 'MitAssas', 'Mansoura-West', 'Aga'],
    'H5974': ['ElHamul', 'Deshisha', 'AboDeshisha', 'A.Dshisha'],
    'H6009': ['BeverlyHills', 'October1', 'Beverly', 'Zayed3-poc2', 'Zayed'],
    'H6021': ['ZohourCairo', 'Elzehour', 'ZhorCairo', 'Zohour'],
    'H6025': ['Zayed1', 'Zayed1-poc2', 'Zayed'],
    'H6114': ['Maghagha', 'BeniMazar-poc2', 'Maghagha-poc2', 'ATN'],
    'H6118': ['5TH-GATHERING', '5th', '5thGathering', '5Gathring', '5thGather', '5th Gathering'],
    'H6461': ['Shkh-Haroon', 'Sheikh', 'Shiekh'],
    'H6462': ['Dar', 'DarElsalamUPPER', 'ElBalyana'],
    'H6476': ['ElBalana', 'Balana-poc2'],
    'H6537': ['Mokattam', 'MOKATTAM-TE', 'Mokattam-poc2'],
    'HA5103': ['PTN', 'Foka-poc2'],
    'HA7105': ['Ramsis'],
    'HA9137': ['POC13', 'SidiGaber'],
    'HA9902': ['Agami', 'AgamiHanovile', 'AgmiHnovil', 'ElMax'],
    'HA9904': ['ElKasr', 'AlKasr-poc2', 'Matrouh-poc2'],
    'HA9905': ['Marbella', 'Marabella-poc2'],
    'HA9906': ['Marina-poc2', 'Marina', 'BadrVrginea'],
    'HA9907': ['Matrouh2', 'Matrouh2-poc2', 'Matrouh-poc2', 'Matrouh'],
    'HA9909': ['MustafaKamel-poc2', 'MostafaKamel', 'Mustafa', 'Most'],
    'HA9910': ['Sanstephano', 'SanStphno'],
    'HA9912': ['RasElHekma'],
    'HA9999': ['ElNubariya', 'Nubareya-poc2', 'Nubareya', 'El'],
    'HD0028': ['Shirbin'],
    'HD3171': ['Ashmoun'],
    'HD3224': ['Faqus', 'Faqous'],
    'HD3499': ['Sidi', 'Biyala', 'KafrElSheikh-poc2', 'SidiGhazi', 'Sidi Ghazi'],
    'HD3723': ['AbuHammad', 'ELTalELkebir-poc2', 'ElTal-ElKebeer', 'AlQurein', 'Abo Kebir', 'Zagazig'],
    'HD3854': ['ElHamoulMonofeya', 'Ashmoun', 'Hamoul', 'El'],
    'HD3887': ['NEWDemiat-poc2', 'New-Dmyat', 'NewDumyat', 'NewDamietta', 'New-Dumyat', 'D6328-New-Dmyat', 'New'],
    'HD4242': ['Damietta', 'DAMEITTA'],
    'HD4244': ['Gamasa'],
    'HD4245': ['ElGamil'],
    'HD4423': ['Al', 'ELShamoot', 'AlShomout', 'Alshamoot-poc2', 'El Shamoot', 'ALShamoot', 'ShibinELQanater-poc2'],
    'HD4567': ['Qualiub', 'QanaterKhayria', 'ElKhanka-poc2'],
    'HD4570': ['Mansoura', 'MANSOURA-poc2'],
    'HD4571': ['Itay-ElBaroud-MW', 'El', 'ItayBaroud'],
    'HD4575': ['RasElBar', 'RasElBar-poc2'],
    'HD4576': ['ELSadat', 'SadatCity-poc2', 'Sadat'],
    'HD4577': ['Zagazig', 'Zagazig-poc2', 'Damas', 'AbuHammad', 'DyarbNegm'],
    'HD4770': ['ShibinELQanater-poc2', 'Al', 'AlShomout', 'El', 'ElKhanka-poc2', 'ELShamoot', 'ALShamoot', 'ElKhanka', 'Obour1'],
    'HD6971': ['ElTal-ElKebeer', 'AbuHammad', 'Faqus', 'Bilbeis'],
    'HD6972': ['Dyarb negm', 'PTN', 'Kafr', 'KafrSaqr'],
    'HD6973': ['Faraskour', 'Dikirnis', 'Faraskur', 'Dikirans-poc2', 'PTN'],
    'HD6974': ['AwladSaqr', 'MinyetElNasr', 'KafrSaqr'],
    'HD6975': ['Aga', 'AGA-poc2'],
    'HD6978': ['Abu'],
    'HJ3771': ['Shabramant', 'GIZA'],
    'HJ9900': ['Mnsh'],
    'HJ9901': ['Dokki', 'Mohandesien'],
    'HJ9902': ['Omraneya', 'OMRANYA', 'SHABRAMANT'],
    'HJ9903': ['Kerdasa'],
    'HJ9905': ['October2', 'October5', '6th', 'HQ-PTN-POC13'],
    'HJ9906': ['Boulaq', 'BoulaqElDakrour-poc2', 'Boulaq El Dakrour-poc2', 'SaftEllaban'],
    'HJ9907': ['ElWarrak-poc2', 'Warak', 'ElWarrak', 'ElWarak'],
    'HJ9908': ['Saftelaban', 'SaftEllaban', 'Saft', 'Saftlaban', 'Saftelaban-poc2'],
    'HJ9910': ['Zayed2', 'AboRawash'],
    'HJ9911': ['SVC2'],
    'HJ9913': ['AboRawash'],
    'HJ9916': ['Shabramnt', 'Shabramant', 'Shobramant-poc2', 'Maadi3', 'Shobramant', 'SHABRAMAN'],
    'HJ9917': ['Ayat'],
    'HK2132': ['Tura'],
    'HK2327': ['ElMadina', 'MarkazELMadina-poc2', 'Madina', 'MarkzElMadina', 'MarkazElMadina'],
    'HK2392': ['Ganoub-Elmostasmereen', 'GanoubELmostasmereen-poc2', 'HK2392', 'GANOUB', 'SouInv', 'Rehab-poc2', 'Ganoub Elmostasmreen-poc2', 'South', 'GanoubElmostasmereen'],
    'HK4450': ['BadrCityPTT-poc2', 'BadrCity', 'BadrCity-poc2', 'Madinety', 'Badr', 'Badrcity-ptt'],
    'HK4740': ['1stGathering', '1ST'],
    'HK5533': ['Obour', 'ElObour-poc2', 'Obour1', 'SHROUK', 'ElKhanka-poc2', 'El Obour2-poc2'],
    'HK5542': ['Madinety', 'Madinety-poc2', 'MADINTY', 'Shorook'],
    'HK5556': ['ElRehab', 'REHAB', 'Rehab-poc2'],
    'HK8005': ['Marg-poc2', 'ELMARG', 'El', 'ElMarg-poc2'],
    'HK8007': ['Abbassia', 'Ramsis1'],
    'HK8008': ['HadayekHelwan-poc2', 'Hadayek Helwan', 'HadykHelwan'],
    'HK8011': ['NasrCity2', 'Nasr2', 'Nasr'],
    'HK8012': ['ElNozha-poc2', 'Nozha1-poc2', 'EIN', 'Nozha1', 'Nozha', 'AinShams', 'El-Nozha-poc2'],
    'HK8013': ['MansheitNasser', 'Ramsis1', 'BabElLouk', 'RodElfarag', 'Ramsis', 'Imbaba', 'Zamalek', 'Abbassia', 'Dokki', 'Shobra', 'BabElLouk-poc2', 'SHOUBRA', 'Ramses-poc2', 'Ramsis2'],
    'HK8015': ['ShoubraElKheima', 'Shoubra', 'SHOUBRAELKHIMA', 'SHOUBRAEL', 'ShoubraElKheima-poc2'],
    'HK8016': ['RodElFarag-poc2', 'RodElfarag'],
    'HK8017': ['Ameriya', 'ElAmeriya-poc2'],
    'HK8020': ['ELMARG', 'Marg-poc2'],
    'HK8022': ['Nasr4', 'NasrCity4-poc2', 'NasrCity4', 'NASR'],
    'HK8023': ['Mokattam2', 'Mokattam2-poc2'],
    'HK8026': ['POC13', 'MOK', 'MOKATTAM2', 'MOKKATAM', 'Mokattam', 'Mnsht', 'Almaza', 'MokattamMTX'],
    'HN2200': ['SidiGaber', 'Sidi', 'SanStphno', 'SidiBishr', 'Sanstephano', 'San'],
    'HP9901': ['AinShams', 'NOZHA1', 'Nozha', 'Heliopolis-Mw-001'],
    'HP9902': ['Shabramnt', 'DALLAH'],
    'HR1293': ['CharmingSharm', 'Chsharm', 'SharmElsheikh', 'Sharm2'],
    'HR1294': ['SUEZ', 'Suez-poc2'],
    'HR1297': ['Marsa', 'MarsaAlam'],
    'HR1298': ['Abu', 'AbuRudeis'],
    'HR1299': ['AboZenima'],
    'HR1300': ['BerElAbd', 'BirElAbd', 'Ismailia-poc2'],
    'HR1301': ['Bir'],
    'HR1302': ['Dahab', 'Dahab-poc2'],
    'HR1303': ['Nekhel'],
    'HR1304': ['Sharm1', 'SharmElSheikh1', 'SharmElSheikh1-poc2'],
    'HR1305': ['SharmElsheikh', 'Sharm2', 'SharmElSheikh2-poc2', 'CharmingSharm'],
    'HR1306': ['TABA'],
    'HR1307': ['Galala'],
    'HR1310': ['St. Catherines-poc2'],
    'HR1311': ['WadiFeran'],
    'HR2515': ['Gineve'],
    'HR2517': ['MubarakPortSaid-poc2', 'Mubarak-PortSaid-poc2'],
    'HR2542': ['ElsalamSuez', 'ElSalam', 'ElSalamSuez-poc2', 'Ataqa2'],
    'HR2545': ['PortFouad'],
    'HR2561': ['SheikhZayedIsmaillia'],
    'HR2757': ['ElGouna', 'El Gouna-poc2'],
    'HR2893': ['MakadyBay', 'Hurghada', 'MakadyBay-poc2'],
    'HR3105': ['QntraWest', 'QantaraWest', 'Ismailia-poc2', 'Qantara West-poc2'],
    'HR4000': ['Hurghada', 'HurgadaTouristic', 'HurghadaTourstic'],
    'HR5017': ['Port'],
    'HR5489': ['Halayeb'],
    'HU1394': ['Managem'],
    'HU1395': ['Aswan'],
    'HU1397': ['Edfo-poc2', 'Edfo', 'ELDAKHLA'],
    'HU1398': ['ElBalyana', 'Dar'],
    'HU1399': ['Farafra-poc2'],
    'HU1400': ['Fayoum1', 'Fayoum-poc2', 'Fayoum2-poc2'],
    'HU1401': ['Girga', 'Girga-poc2'],
    'HU1403': ['Komambo-poc2', 'Komombo', 'ELDekka', 'DRAW'],
    'HU1404': ['Mallawi'],
    'HU1405': ['NagaHammady', 'NagHammady-poc2'],
    'HU1406': ['BarisOasis'],
    'HU1407': ['Tima-poc2', 'Tima'],
    'HU1408': ['Sanhour'],
    'HU1409': ['AswanEast', 'ASWAN', 'AswanEast-poc2'],
    'HU1410': ['NewLuxor', 'New', 'New-Luxor-poc2'],
    'HU1413': ['Deshna', 'Deshna-poc2', 'Qena'],
    'HU2030': ['El Wasta-poc2'],
    'HU4060': ['ESNA', 'Edfo-poc2'],
    'HU4407': ['QenaEast-poc2', 'QENA', 'QenaEast', 'Qena-poc2'],
    'HU4592': ['OwaynatEast'],
    'HU6125': ['ElFathAss', 'Al-Fath-poc2', 'ElFath', '01'],
    'HX2021': ['BaraneesAirport'],
    'HX6996': ['AinSukhnaPort', 'AinSokhna', 'Amigo', 'ElAinELsokhna-poc2'],
}

# ======================================================

# لو شغال بـ pythonw (من غير كونسول) مفيش stdout/stdin، فبنجهز بدائل
HAS_CONSOLE = bool(sys.stdin and getattr(sys.stdin, "isatty", lambda: False)())
for _n in ("stdout", "stderr"):
    _st = getattr(sys, _n)
    if _st is None:
        setattr(sys, _n, open(os.devnull, "w", encoding="utf-8", errors="replace"))
    else:
        try:                                    # الكونسول/الملف ممكن يبقى cp1252 فأي print فيه عربي يرمي UnicodeEncodeError
            _st.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

try:
    _HERE = os.path.dirname(os.path.abspath(__file__))
except NameError:
    _HERE = os.getcwd()


def log(*args):
    """بيطبع في الكونسول بس (مفيش ملف log خالص)."""
    try:
        print(" ".join(str(a) for a in args), flush=True)
    except Exception:
        pass


def note(*args):
    """رسائل تشغيل عادية (بداية/قفل/جرس): بتتطبع في الكونسول بس، مش بتتكتب في ملف الـ log."""
    try:
        print(" ".join(str(a) for a in args), flush=True)
    except Exception:
        pass


def log_exc():
    log(traceback.format_exc())


def _crash_log(kind, text):
    """أي كراش/قفل مفاجئ بيتسجل في crash_log.txt جنب الكود (في .pyw مفيش كونسول يوريك الخطأ)."""
    try:
        with open(os.path.join(_HERE, "crash_log.txt"), "a", encoding="utf-8") as f:
            f.write("[%s] %s\n%s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), kind, text))
    except Exception:
        pass


def _thread_hook(args):
    if args.exc_type is not SystemExit:
        _crash_log("thread " + str(getattr(args.thread, "name", "?")) + " died",
                   "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)))


def _main_hook(t, v, tb):
    _crash_log("main thread error", "".join(traceback.format_exception(t, v, tb)))
    sys.__excepthook__(t, v, tb)


threading.excepthook = _thread_hook
sys.excepthook = _main_hook
try:
    import atexit
    import tkinter as _tk_hook
    atexit.register(lambda: _crash_log("exit", "process exited (normal exit / window closed / sys.exit)"))
    _tk_hook.Tk.report_callback_exception = lambda self, t, v, tb: _crash_log(
        "tk callback error", "".join(traceback.format_exception(t, v, tb)))
except Exception:
    pass


def msgbox(text, title="NCE Watch", error=False):
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, text, title, (0x10 if error else 0x40) | 0x40000)
    except Exception:
        log(text)


_lock_sock = None


def acquire_single_instance():
    """بيمنع تشغيل نسختين مع بعض (من غير كونسول مكنتش هتلاحظ)."""
    global _lock_sock
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 47831))
        sock.listen(1)
    except OSError:
        return False
    _lock_sock = sock
    return True


DEBUG = "--debug" in sys.argv
TS_RE = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")

# JavaScript بيتنفذ جوه صفحة NCE ويرجع نص كل صفوف الجدول (بما فيها الـ iframes)
JS_GET_ROWS = """
(function () {
  function rows(doc) {
    return Array.from(doc.querySelectorAll('tr, div[role="row"]'))
      .map(function (r) { return r.innerText || ''; })
      .filter(function (t) { return t.trim().length > 0; });
  }
  var out = rows(document);
  document.querySelectorAll('iframe').forEach(function (f) {
    try { out = out.concat(rows(f.contentDocument)); } catch (e) {}
  });
  return out;
})()
"""


# ================= اتصال بالكروم (بدون chromedriver / selenium) =================
class WebSocketClient:
    """Minimal WebSocket client (standard library only) for Chrome DevTools Protocol."""

    def __init__(self, url, timeout=10):
        m = re.match(r"ws://([^/:]+):(\d+)(/.*)", url)
        if not m:
            raise ValueError("bad websocket url: " + url)
        host, port, path = m.group(1), int(m.group(2)), m.group(3)
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        self.buf = b""
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        while b"\r\n\r\n" not in self.buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("connection closed during handshake")
            self.buf += chunk
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n")[0] + b" ":
            raise ConnectionError("websocket handshake failed: " + head.split(b"\r\n")[0].decode(errors="replace"))

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("connection closed")
            self.buf += chunk
        data, self.buf = self.buf[:n], self.buf[n:]
        return data

    def _send_frame(self, opcode, payload):
        header = bytearray([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += n.to_bytes(2, "big")
        else:
            header.append(0x80 | 127)
            header += n.to_bytes(8, "big")
        mask = os.urandom(4)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def send(self, text):
        self._send_frame(0x1, text.encode("utf-8"))

    def recv(self):
        message = b""
        while True:
            b1, b2 = self._read(2)
            fin, opcode = b1 & 0x80, b1 & 0x0F
            length = b2 & 0x7F
            if length == 126:
                length = int.from_bytes(self._read(2), "big")
            elif length == 127:
                length = int.from_bytes(self._read(8), "big")
            mask = self._read(4) if b2 & 0x80 else None
            payload = self._read(length)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:
                raise ConnectionError("websocket closed by Chrome")
            if opcode == 0x9:
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            message += payload
            if fin:
                return message.decode("utf-8")

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


def http_json(path):
    # ProxyHandler({}) = ignore system/corporate proxy for localhost
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f"http://{DEBUGGER_ADDRESS}{path}", timeout=5) as r:
        return json.loads(r.read().decode("utf-8"))


def cdp_evaluate(ws_url, expression):
    ws = WebSocketClient(ws_url)
    try:
        ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                            "params": {"expression": expression, "returnByValue": True}}))
        while True:
            msg = json.loads(ws.recv())
            if msg.get("id") == 1:
                if "error" in msg:
                    raise RuntimeError(msg["error"].get("message", "CDP error"))
                res = msg.get("result", {})
                if "exceptionDetails" in res:
                    raise RuntimeError("JS error in page")
                return res.get("result", {}).get("value")
    finally:
        ws.close()


# ======================= الصوت والرسالة =======================
SOUND_FILE = os.path.join(os.environ.get("TEMP", "."), "nce_alert_chime.wav")


def make_sound_file():
    """Generates a modern 'chime' alert sound (3 rising notes + pause), loops while alert is active."""
    import math
    import struct
    import wave

    rate = 44100
    notes = [(784.0, 0.00), (987.8, 0.18), (1318.5, 0.36), (987.8, 0.72), (1318.5, 0.90)]
    total = 2.0
    n = int(rate * total)
    buf = [0.0] * n
    for freq, start in notes:
        i0 = int(start * rate)
        length = int(0.55 * rate)
        for i in range(length):
            if i0 + i >= n:
                break
            t = i / rate
            env = min(1.0, i / (0.005 * rate)) * math.exp(-5.0 * t)  # fast attack, smooth decay
            tone = (math.sin(2 * math.pi * freq * t)
                    + 0.35 * math.sin(2 * math.pi * freq * 2 * t)
                    + 0.12 * math.sin(2 * math.pi * freq * 3 * t))
            buf[i0 + i] += 0.45 * env * tone
    peak = max(1e-9, max(abs(x) for x in buf))
    with wave.open(SOUND_FILE, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(struct.pack("<h", int(32000 * x / peak)) for x in buf))


def start_sound():
    try:
        import winsound
        if not os.path.exists(SOUND_FILE):
            make_sound_file()
        winsound.PlaySound(SOUND_FILE, winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_LOOP)
    except Exception as e:
        log("Sound error (chime could not play):", e)


def stop_sound():
    try:
        import winsound
        winsound.PlaySound(None, winsound.SND_PURGE)
    except Exception:
        pass


def _fallback_message(items):
    text = "\n\n".join(f"{label}\nDown for {m:.0f} min  (since {fmt_clock(since)})" for m, label, since in items[:8])
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, text, "NCE ALARM - Link Down", 0x30 | 0x40000 | 0x10000)
    except Exception:
        log(text)
        time.sleep(10)


def port_open():
    host, port = DEBUGGER_ADDRESS.split(":")
    try:
        with socket.create_connection((host, int(port)), timeout=1):
            return True
    except OSError:
        return False


def connect():
    """Make sure the monitor Chrome is running (launch it if not)."""
    if port_open():
        return
    chrome = next((c for c in CHROME_PATHS if os.path.exists(c)), None)
    if not chrome:
        raise RuntimeError("chrome.exe not found - edit CHROME_PATHS at the top of the file")

    port = DEBUGGER_ADDRESS.split(":")[-1]
    cmd = [
        chrome,
        f"--remote-debugging-port={port}",
        "--remote-allow-origins=*",
        f"--user-data-dir={PROFILE_DIR}",
        # keep the page refreshing even when covered by other windows
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--disable-backgrounding-occluded-windows",
    ]
    if NCE_URL:
        cmd.append(NCE_URL)
    note("Launching monitor Chrome window...")
    subprocess.Popen(cmd)
    note("Log in to NCE in that window and open your alarm view (first time only).")

    for _ in range(30):
        if port_open():
            return
        time.sleep(1)
    raise RuntimeError("Chrome did not open the debugging port")


# بيتنفذ جوه الصفحة على كل الـ arrays الحية في الذاكرة: بيرجّع كل array فيها alarms (Alias=...) كصفوف نصية
# (النصوص + وقت واحد: Last Occurred لو موجود). كل array لوحدها عشان نختار بعدين اللي الجدول بيرسم منها.
SCAN_ARRAYS_FN = """
function () {
  var KEYS = [/last.?occur|lastoccur/i, /occur|raise|arise/i, /last.?modif|modif.*(time|date)|updat.*(time|date)/i, /time|date/i];
  var TSTXT = /\\d{4}-\\d{2}-\\d{2}[ T]\\d{2}:\\d{2}:\\d{2}/;
  var ALARMTXT = /Alias=|If Name=|(^|[^A-Za-z0-9])LR[\\s_\\-]?\\d{2,}/i;
  var arrays = [], scanned = 0;
  function pad(n) { return (n < 10 ? '0' : '') + n; }
  function fmt(ms) {
    var d = new Date(ms);
    return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + ' ' + pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
  }
  function toTime(v) {
    if (typeof v === 'number') {
      if (v > 1.2e12 && v < 4.2e12) return fmt(v);
      if (v > 1.2e9 && v < 4.2e9) return fmt(v * 1000);
      return null;
    }
    if (typeof v === 'string') {
      var m = v.match(TSTXT);
      if (!m) return null;
      if (/(Z|[+-]\\d{2}:?\\d{2})$/.test(v.trim())) { var ms = Date.parse(v); if (!isNaN(ms)) return fmt(ms); }
      return m[0].replace('T', ' ');
    }
    return null;
  }
  function flat(rec, out, prefix, depth) {
    var k, v;
    if (Array.isArray(rec)) { for (k = 0; k < rec.length && k < 80; k++) out.push([prefix + k, rec[k]]); return out; }
    for (k in rec) {
      try { v = rec[k]; } catch (e) { continue; }
      if (v && typeof v === 'object' && !Array.isArray(v) && depth > 0 && !(v instanceof Date)) flat(v, out, prefix + k + '.', depth - 1);
      else out.push([prefix + k, v instanceof Date ? v.getTime() : v]);
    }
    return out;
  }
  function looksLikeAlarm(rec) {
    if (!rec || typeof rec !== 'object') return false;
    var items = flat(rec, [], '', 1);
    for (var i = 0; i < items.length; i++) {
      var v = items[i][1];
      if (typeof v === 'string' && v.length < 2000 && ALARMTXT.test(v)) return true;
    }
    return false;
  }
  function rowOf(rec) {
    var texts = [], times = {}, items = flat(rec, [], '', 1), i, t, k, v;
    for (i = 0; i < items.length; i++) {
      k = items[i][0]; v = items[i][1];
      t = toTime(v);
      if (t && /clear|restor|recover/i.test(k)) return null;   // alarm اتصلح (فيه وقت clear) = مش واقع
      if (t) { times[k] = t; continue; }
      if (typeof v === 'string' && v.length < 800) texts.push(v);
      else if (typeof v === 'number' && Math.abs(v) < 1e9) texts.push(String(v));
    }
    var keys = Object.keys(times), pick = null;
    for (i = 0; i < KEYS.length && !pick; i++) {
      var hit = keys.filter(function (x) { return KEYS[i].test(x); });
      if (hit.length) pick = hit.map(function (x) { return times[x]; }).sort()[0];
    }
    if (!pick && keys.length) pick = keys.map(function (x) { return times[x]; }).sort()[0];
    return pick ? texts.join('\\t') + '\\t' + pick : null;
  }
  for (var i = 0; i < this.length; i++) {
    try {
      var a = this[i];
      if (!a || a.length < 2 || a.length > 300000) continue;
      scanned++;
      if (!(looksLikeAlarm(a[0]) || looksLikeAlarm(a[1]) || looksLikeAlarm(a[2]))) continue;
      var seen = new Set(), rows = [];
      for (var j = 0; j < a.length && j < 30000; j++) {
        var rec = a[j];
        if (!rec || typeof rec !== 'object') continue;
        var row = rowOf(rec);
        if (row && !seen.has(row)) { seen.add(row); rows.push(row); }
      }
      if (rows.length) arrays.push({ rows: rows });
    } catch (e) {}
  }
  arrays.sort(function (x, y) { return y.rows.length - x.rows.length; });
  return { arrays: arrays.slice(0, 12), scanned: scanned };
}
"""


def heap_call(ws_url, fn):
    """بينفذ الدالة fn على كل الـ arrays الحية في كل frame في التاب ويرجع قيمة كل frame."""
    ws = WebSocketClient(ws_url, timeout=120)
    state = {"id": 0, "contexts": []}

    def call(method, params=None):
        state["id"] += 1
        mid = state["id"]
        ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(ws.recv())
            if msg.get("method") == "Runtime.executionContextCreated":
                state["contexts"].append(msg["params"]["context"])
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(msg["error"].get("message", "CDP error"))
                return msg.get("result", {})

    found = []
    try:
        call("Runtime.enable")
        for ctx in state["contexts"]:
            aux = ctx.get("auxData") or {}
            origin = ctx.get("origin", "")
            if aux.get("isDefault") is False or origin.startswith(("chrome-extension", "devtools")):
                continue
            try:
                proto = call("Runtime.evaluate", {"expression": "Array.prototype", "contextId": ctx["id"]})["result"]["objectId"]
                arrs = call("Runtime.queryObjects", {"prototypeObjectId": proto, "objectGroup": "nceflap"})["objects"]["objectId"]
                res = call("Runtime.callFunctionOn", {"objectId": arrs, "functionDeclaration": fn,
                                                      "returnByValue": True, "objectGroup": "nceflap"})
                if "exceptionDetails" in res:
                    continue
                found.append(res.get("result", {}).get("value") or {})
            except Exception:
                continue
        try:
            call("Runtime.releaseObjectGroup", {"objectGroup": "nceflap"})
            call("Runtime.disable")
        except Exception:
            pass
    finally:
        ws.close()
    return found


def heap_arrays(ws_url):
    """كل قوايم الـ alarms الموجودة في ذاكرة التاب (كل frame): [[row, ...], ...]."""
    return [a.get("rows", []) for val in heap_call(ws_url, SCAN_ARRAYS_FN) for a in val.get("arrays", [])]


# تشخيص: python nce_alarm_monitor.pyw --heap-dump LR1957   (بيطبع السجلات الخام اللي في ذاكرة الصفحة)
DUMP_FN = """
function () {
  var Q = __Q__, out = [];
  for (var i = 0; i < this.length && out.length < 4; i++) {
    try {
      var a = this[i];
      if (!a || a.length < 2 || a.length > 300000) continue;
      for (var j = 0; j < a.length && out.length < 4; j++) {
        var r = a[j];
        if (!r || typeof r !== 'object') continue;
        var s;
        try { s = JSON.stringify(r); } catch (e) { continue; }
        if (s && s.indexOf(Q) >= 0) out.push(s.slice(0, 1500));
      }
    } catch (e) {}
  }
  return { recs: out };
}
"""


def heap_dump(q):
    for t in http_json("/json"):
        if t.get("type") != "page" or t.get("url", "").startswith("devtools://") or is_flap_tab(t) or not t.get("webSocketDebuggerUrl"):
            continue
        print("TAB:", t.get("url", "")[:100])
        for val in heap_call(t["webSocketDebuggerUrl"], DUMP_FN.replace("__Q__", json.dumps(q))):
            for r in val.get("recs", []):
                print(r, "\n")


def _row_key(row):
    """هوية الصف: اسم الـ alarm (Alias) + الجهاز + البورت."""
    line = " | ".join(p.strip() for p in str(row).replace("\t", "\n").split("\n") if p.strip())
    alias = _alias_text(line)
    if not alias:
        return ""
    pm = re.search(r"If\s+Name=(\S+)", line)
    return alias + "|" + row_node(line)[1] + "|" + (pm.group(1) if pm else "")


_full_cache = {}      # ws_url -> {"t", "extra"}
_full_note = {"n": None}


def full_page_extra(ws_url, dom_rows):
    """الصفوف اللي في القايمة الكاملة (ذاكرة الصفحة) ومش ظاهرة في الـ DOM. بنختار بس القايمة اللي الجدول بيرسم منها:
    اللي فيها الصفوف الظاهرة دلوقتي (تطابق 60% على الاقل)، فمنخدش قوايم قديمة/تانية. لو معرفناش نتأكد بنرجع فاضي."""
    now = time.time()
    c = _full_cache.get(ws_url)
    if c and now - c["t"] < FULL_SCAN_EVERY_SECONDS:
        return c["extra"]
    dom_keys = {k for k in (_row_key(r) for r in dom_rows) if k}
    extra = []
    if len(dom_keys) >= 3:
        seen = set(dom_keys)
        for rows in heap_arrays(ws_url):
            keyed = {}
            for r in rows:
                k = _row_key(r)
                if k:
                    keyed.setdefault(k, r)
            if len(dom_keys & set(keyed)) / len(dom_keys) >= 0.6:
                for k, r in keyed.items():
                    if k not in seen:
                        seen.add(k)
                        extra.append(r)
    _full_cache[ws_url] = {"t": now, "extra": extra}
    if _full_note["n"] != len(extra):
        _full_note["n"] = len(extra)
        note(f"[page] {len(dom_keys)} visible rows + {len(extra)} more from the full alarm list (no scrolling needed)")
    return extra


# ======================= قراءة الـ alarms من الـ REST بتاع NCE (كل الصفوف من غير zoom) =======================
API_HOOK_JS = """
(function () {
  var T; try { T = window.top; T.document; } catch (e) { T = window; }
  function hook(w) {
    try {
      if (w.__nceHook2 || !w.XMLHttpRequest) return;
      w.__nceHook2 = 1;
      var P = w.XMLHttpRequest.prototype, O = P.open, S = P.send, H = P.setRequestHeader;
      P.open = function (m, u) { this.__u = u; this.__h = {}; return O.apply(this, arguments); };
      P.setRequestHeader = function (k, v) { try { this.__h[k] = v; } catch (e) {} return H.apply(this, arguments); };
      P.send = function (b) {
        try {
          var u = String(this.__u || '');
          if (u.indexOf('/commands') >= 0 && typeof b === 'string') {
            var m = /_cmd=([0-9]+)/.exec(u), cmd = m ? m[1] : '?';
            var cap = { url: new URL(u, w.location.href).href, headers: this.__h, body: b };
            T.__nceCaps = T.__nceCaps || {};
            T.__nceCaps[cmd] = cap;
            if (cmd === '1103') T.__nceCap = cap;
          }
        } catch (e) {}
        return S.apply(this, arguments);
      };
    } catch (e) {}
    try { for (var i = 0; i < w.frames.length; i++) hook(w.frames[i]); } catch (e) {}
  }
  hook(window);
  return 1;
})()
"""

API_FETCH_JS = """
(async function () {
  var T; try { T = window.top; T.document; } catch (e) { T = window; }
  var c = T.__nceCap;
  if (!c) {                      // خلّي الصفحة تبعت الطلب: نفس تأثير تحريك الماوس على الجدول
    try {
      var all = [];
      (function col(w) { all.push(w); try { for (var i = 0; i < w.frames.length; i++) col(w.frames[i]); } catch (e) {} })(T);
      var moved = [];
      all.forEach(function (w) {
        try {
          w.dispatchEvent(new Event('resize'));
          var els = w.document.querySelectorAll('*');
          for (var k = 0; k < els.length && moved.length < 40; k++) {
            var el = els[k];
            if (el.scrollHeight > el.clientHeight + 20 && el.clientHeight > 50) {
              var oy = w.getComputedStyle(el).overflowY;
              if (oy === 'auto' || oy === 'scroll') {
                var old = el.scrollTop;
                el.scrollTop = old + 2;
                el.dispatchEvent(new Event('scroll', { bubbles: true }));
                el.dispatchEvent(new WheelEvent('wheel', { deltaY: 2, bubbles: true }));
                moved.push([el, old]);
              }
            }
          }
        } catch (e) {}
      });
      await new Promise(function (r) { setTimeout(r, 2500); });
      moved.forEach(function (m) { try { m[0].scrollTop = m[1]; m[0].dispatchEvent(new Event('scroll', { bubbles: true })); } catch (e) {} });
    } catch (e) {}
    c = T.__nceCap;
  }
  if (!c) {                      // مفيش 1103: لو اي طلب تاني فيه modelID/jobId نبني منه 1103
    var caps = T.__nceCaps || {}, ks = Object.keys(caps), tpl = null, info = [];
    for (var q = 0; q < ks.length; q++) {
      var pr = null;
      try { pr = JSON.parse(caps[ks[q]].body).parameters || {}; } catch (e) {}
      info.push(ks[q] + '{' + (pr ? Object.keys(pr).join(',') : '') + '}');
      if (pr && pr.modelID && pr.jobId && !tpl) tpl = { cap: caps[ks[q]], pr: pr };
    }
    if (!tpl) return { ok: false, why: "no 1103 request seen; captured: " + (info.join(' ') || 'nothing') };
    c = {
      url: tpl.cap.url.replace(/_cmd=[0-9]+/, "_cmd=1103"), headers: tpl.cap.headers,
      body: JSON.stringify({ cmd: 1103, parameters: { modelID: tpl.pr.modelID, jobId: tpl.pr.jobId,
        bspSessionId: tpl.pr.bspSessionId, timeMode: 1, versionFlag: false, csns: [], autoRefresh: true, scrollLock: false, from: 1, to: 109 } })
    };
  }
  var b; try { b = JSON.parse(c.body); } catch (e) { return { ok: false, why: "bad request body" }; }
  b.parameters = b.parameters || {};
  b.parameters.from = 1; b.parameters.to = __MAX__;
  b.parameters.versionFlag = false; b.parameters.csns = [];   // الصفحة بتبعت 1103 بالتبادل (versionFlag true = تحديثات بس، false = القايمة كاملة): لازم نطلب القايمة كاملة
  var u = c.url.replace(/_t=[0-9]+/, "_t=" + Date.now());
  var r = await fetch(u, { method: "POST", headers: c.headers, body: JSON.stringify(b), credentials: "include" });
  var t = await r.text();
  return { ok: r.ok, status: r.status, text: t };
})()
"""


def api_eval(ws_url, expr, timeout=60):
    ws = WebSocketClient(ws_url, timeout=timeout)
    try:
        ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                            "params": {"expression": expr, "returnByValue": True, "awaitPromise": True}}))
        while True:
            msg = json.loads(ws.recv())
            if msg.get("id") == 1:
                if "error" in msg:
                    raise RuntimeError(msg["error"].get("message", "CDP error"))
                res = msg.get("result", {})
                if "exceptionDetails" in res:
                    raise RuntimeError("JS error in page")
                return res.get("result", {}).get("value")
    finally:
        ws.close()


def _api_find_records(data):
    """قايمة الـ alarms في رد 1103 = parameters.data. (القايمة الاكبر ممكن تبقى قايمة جوه كل سجل، زي قايمة 8 عناصر 'jumper'، فبنجرب المسار المعروف الأول)."""
    try:
        d0 = data["parameters"]["data"]
        if isinstance(d0, list) and d0 and isinstance(d0[0], dict):
            return [x for x in d0 if isinstance(x, dict)]
    except Exception:
        pass
    best = []

    def walk(x, depth=0):
        nonlocal best
        if depth > 6:
            return
        if isinstance(x, list):
            dicts = [i for i in x if isinstance(i, dict)]
            if len(dicts) > len(best) and len(dicts[0]) >= 6:
                best = dicts
            for i in x[:3]:
                walk(i, depth + 1)
        elif isinstance(x, dict):
            for v in x.values():
                walk(v, depth + 1)

    walk(data)
    return best


def api_records(ws_url):
    """(records, why). records=None لو مفيش طلب اتسجل لسه او الطلب فشل."""
    res = api_eval(ws_url, API_HOOK_JS + ";" + API_FETCH_JS.replace("__MAX__", str(API_MAX_ROWS)))
    if not isinstance(res, dict) or not res.get("ok"):
        return None, (res or {}).get("why") or f"http {(res or {}).get('status')}"
    try:
        data = json.loads(res["text"])
    except Exception:
        return None, "response is not JSON"
    recs = _api_find_records(data)
    return (recs, "") if recs else (None, "no alarm records in response")


def _api_flat(d, prefix=""):
    for k, v in d.items():
        if isinstance(v, dict):
            yield from _api_flat(v, prefix + k + ".")
        else:
            yield prefix + k, v


_API_WHY = {"v": ""}
_API_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-")


def api_rows(ws_url, prefer="occur", skip_cleared=True):
    """صفوف نصية زي صفوف الجدول (اول وقت = Last Occurred / Last Modified للفلابنج). None = استخدم الصفحة."""
    try:
        recs, why = api_records(ws_url)
    except Exception as e:
        recs, why = None, str(e)
    if recs is None:
        _API_WHY["v"] = why
        if DEBUG:
            log(f"  [api] not used: {why}")
        return None
    pats = [r"modif|updat|change", r"latest.?occur|last.?occur"] if prefer == "modif" else [r"latest.?occur|last.?occur", r"^occur"]
    rows = []
    n_clear = n_notime = 0
    for r in recs:
        texts, times, skip = [], {}, False
        for k, v in _api_flat(r):
            if (not isinstance(v, bool) and isinstance(v, (int, float)) and re.search(r"occur|modif|updat|time|date", k, re.I)
                    and (1e9 <= v < 1e10 or 1e12 <= v < 1e13)):
                try:                        # وقت كـ epoch رقم (ثواني او ملي ثانية): نحوله لوقت محلي عشان نقدر نعدّه
                    ts = datetime.fromtimestamp(v / 1000.0 if v >= 1e12 else v).strftime("%Y-%m-%d %H:%M:%S")
                    times.setdefault(k, ts)
                    if skip_cleared and re.search(r"clear|restor|recover", k, re.I):
                        skip = True
                except Exception:
                    pass
                continue
            if isinstance(v, str):
                m = TS_RE.search(v)
                if m and len(v) < 40:
                    times[k] = m.group(0)
                    if skip_cleared and re.search(r"clear|restor|recover", k, re.I):
                        skip = True          # alarm اتصلح
                elif v and len(v) < 800 and not _API_UUID.match(v) and not re.fullmatch(r"[0-9.\-]+", v) \
                        and not (len(v) >= 20 and not re.search(r"[-_ =]", v)):
                    texts.append(v)
            elif skip_cleared and k == "cleared" and v == 1:
                skip = True
        if skip or not times:
            if skip:
                n_clear += 1
            else:
                n_notime += 1
            continue
        if r.get("meName") and r.get("moi"):       # الحقول المعروفة (بدل كل النصوص)
            texts = [str(r["meName"]), str(r["moi"]), str(r.get("alarmName") or "")]
        chosen = ""
        for pat in pats:
            for k, v in times.items():
                if re.search(pat, k, re.I):
                    chosen = v
                    break
            if chosen:
                break
        chosen = chosen or max(times.values())
        txt = chosen + "\t" + "\t".join(texts)
        rows.append(txt)
        ip = _ip_of(r)
        if ip:
            ROW_IP[txt] = ip
    if DEBUG:
        log(f"  [api] {len(recs)} records -> {len(rows)} rows (cleared: {n_clear}, no timestamp: {n_notime})")
    if recs and not rows:
        # الـ API رجّع سجلات بس مفيش ولا صف طلع منها: غالباً شكل الـ JSON مختلف عن المتوقع، فنقرا الصفوف الظاهرة في الصفحة بدل ما نشوف "0"
        why = f"{len(recs)} records but no usable rows (cleared: {n_clear}, no timestamp: {n_notime})"
        _API_WHY["v"] = why
        if DEBUG:
            try:
                sample = {k: (str(v)[:40]) for k, v in list(_api_flat(recs[0]))[:40]}
                log(f"  [api] {why} - falling back to visible rows. first record: {sample}")
            except Exception:
                log(f"  [api] {why} - falling back to visible rows")
        return None
    return rows


IPV4_RE = re.compile(r"(?<![\d.])((?:\d{1,3}\.){3}\d{1,3})(?![\d.])")
SSH_ENABLED = {"v": True}      # سويتش SSH: False = الكود شغال زي زمان (من غير Utilization ومن غير ما يدخل على اي نود)
TACACS_SET = {"v": False}     # True لما يتدخل حساب TACACS (من شاشة الدخول أو من سويتش SSH) - لو لأ والسويتش اتفتح بيطلبه
AUTO_SEND = {"v": False}     # False = Manual (زرار Send)، True = Automatic (التمب بيتبعت لوحده)
AUTO_MISSING_WAIT = 60         # في Automatic: لو التمب ناقص جزء (الهاب لسه مش لاقيينه) بنستنى كام ثانية قبل ما نبعته
ROW_IP = {}           # نص الصف -> IP الجهاز اللي الـ alarm جاي منه
ROW_SRC = {"api": 0, "dom": 0}      # الصفوف اتقرت من الـ API (فيها IP) ولا من الشاشة (مفيهاش IP)


def _ip_of(rec):
    """IP النود = حقل address في سجل الـ alarm (رد طلب الصفحة POST .../rest/fmwebsite/v1/commands?_cmd=1103)."""
    a = rec.get("address")
    return a if isinstance(a, str) and IPV4_RE.fullmatch(a) else None


def api_dump():
    """تشخيص: python nce_alarm_monitor.pyw --api-dump"""
    for t in http_json("/json"):
        if t.get("type") != "page" or t.get("url", "").startswith("devtools://") or not t.get("webSocketDebuggerUrl"):
            continue
        print("TAB:", t.get("url", "")[:110])
        try:
            recs, why = api_records(t["webSocketDebuggerUrl"])
        except Exception as e:
            recs, why = None, str(e)
        if recs is None:
            print("  not available:", why)
            continue
        print(f"  {len(recs)} records; first record:")
        print(json.dumps(recs[0], ensure_ascii=False)[:600])
        print("  time fields:", {k: v for k, v in _api_flat(recs[0]) if isinstance(v, str) and TS_RE.search(v) and len(v) < 40})
        rows = api_rows(t["webSocketDebuggerUrl"]) or []
        print(f"  -> {len(rows)} rows, first: {rows[0][:300] if rows else ''}")


_login_warn = {"t": 0.0}


# ======================= مراقبة صفحات المونيتور (اتقفلت / علقت / خرجت من NCE) =======================
page_lock = threading.RLock()
page_state = {}     # key (id التاب، او "flap") -> {"name", "problem", "since", "last_alert", "fails"}


def _tab_name(t):
    title = (t.get("title") or "").strip()
    if not title or title.lower().startswith(("http", "10.")):
        m = re.search(r"_t=\d+", t.get("url", ""))
        title = "NCE page " + (m.group(0) if m else "")
    return title.strip()[:60]


def _page_emit_locked(now):
    due = []
    for st in page_state.values():
        if not st["problem"]:
            continue
        la = st["last_alert"]
        if la is None or (PAGE_REMIND_MINUTES > 0 and (now - la).total_seconds() >= PAGE_REMIND_MINUTES * 60):
            due.append((st["name"], st["problem"], st["since"]))
            st["last_alert"] = now
    if not due:
        return
    for name, problem, _ in due:
        note(f"[pages] {name}: {problem}")
    if UI_INSTANCE is not None:
        UI_INSTANCE.page_alerts.put(due)
    else:
        text = "\n".join(f"{n}  -  {pr}" for n, pr, _ in due)
        threading.Thread(target=msgbox, args=(text + "\n\nOpen the page again in the monitor Chrome window.",
                                              "NCE Watch - monitor page problem", True), daemon=True).start()


def page_report(key, name, problem):
    """problem=None -> الصفحة تمام. غير كده بيطلع تنبيه اول مرة (وبعدها كل PAGE_REMIND_MINUTES لو لسه موجودة)."""
    if not PAGE_WATCH:
        return
    now = datetime.now()
    with page_lock:
        st = page_state.get(key)
        if st is None:
            for k, o in list(page_state.items()):        # صفحة جديدة بنفس الاسم = هي اللي اتفتحت تاني بعد ما اتقفلت
                if k != key and o["name"] == name and (o["problem"] or "").startswith("closed"):
                    del page_state[k]
                    note(f"[pages] {name}: opened again")
                    break
            st = page_state[key] = {"name": name, "problem": None, "since": now, "last_alert": None, "fails": 0}
        st["name"] = name
        if problem is None:
            if st["problem"]:
                note(f"[pages] {name}: back to normal")
            st["problem"], st["last_alert"], st["fails"] = None, None, 0
            return
        if st["problem"] != problem:
            st["problem"], st["since"], st["last_alert"] = problem, now, None
        _page_emit_locked(now)


def page_tab_result(key, name, ok, login=False):
    """نتيجة قراية صفحة في الفحص ده."""
    if not PAGE_WATCH:
        return
    if login:
        page_report(key, name, "logged out of NCE - log in again")
        return
    with page_lock:
        st = page_state.get(key)
        if ok:
            fails = 0
        else:
            fails = (st["fails"] if st else 0) + 1
    if ok:
        page_report(key, name, None)
        return
    page_report(key, name, None if fails < PAGE_FAIL_SCANS else "not responding (hung) - reload it")
    with page_lock:
        if key in page_state:
            page_state[key]["fails"] = fails


def page_chrome_closed():
    """كروم المونيتور نفسه اتقفل: كل الصفحات اللي كانت متراقبة اتقفلت."""
    if not PAGE_WATCH or port_open():
        return
    with page_lock:
        keys = list(page_state.items())
    if not keys:
        page_report("chrome", "Monitor Chrome window", "closed (reopened - open your pages again)")
    for k, st in keys:
        if not (st["problem"] or "").startswith("closed"):
            page_report(k, st["name"], "closed (the whole Chrome window was closed)")
    with page_lock:
        _page_emit_locked(datetime.now())


def collect_rows():
    """Reads table rows from every open Chrome tab of the monitor window."""
    tabs = http_json("/json")  # raises if Chrome is not reachable -> main will reconnect
    ROW_IP.clear()
    ROW_SRC.update(api=0, dom=0)
    all_rows = []
    present_ids = {t.get("id") for t in tabs}
    for t in tabs:
        url = t.get("url", "")
        if t.get("type") != "page" or url.startswith("devtools://") or is_flap_tab(t):
            continue
        if "login.action" in url and time.time() - _login_warn["t"] > 120:
            _login_warn["t"] = time.time()
            note("[monitor] a tab is on the NCE login page - log in again (nothing is monitored there)")
        if TAB_URL_CONTAINS and TAB_URL_CONTAINS not in url:
            continue
        ws_url = t.get("webSocketDebuggerUrl")
        if not ws_url:
            continue
        pkey, pname = t.get("id"), _tab_name(t)
        with page_lock:
            watch = PAGE_WATCH and ("Common_Alarm" in url or "fmAlarm" in url or pkey in page_state)
        login = "login.action" in url
        try:
            rows = api_rows(ws_url) if (API_READ and ("Common_Alarm" in url or "fmAlarm" in url)) else None
            src_api = rows is not None
            ROW_SRC["api" if src_api else "dom"] += 1
            if rows is None:
                rows = cdp_evaluate(ws_url, JS_GET_ROWS) or []
            if FULL_PAGE_READ and not src_api:                      # الصفوف اللي مش ظاهرة (تحت / ورا الاسكرول) من ذاكرة الصفحة
                try:
                    rows = rows + full_page_extra(ws_url, rows)
                except Exception as e:
                    if DEBUG:
                        log(f"  tab: {url[:90]} -> full page read failed: {e}")
            all_rows += rows
            if watch:
                page_tab_result(pkey, pname, True, login=login)
            if DEBUG:
                log(f"  tab: {url[:90]} -> {len(rows)} rows")
        except Exception as e:
            if watch:
                page_tab_result(pkey, pname, False, login=login)
            if DEBUG:
                log(f"  tab: {url[:90]} -> error: {e}")
    if PAGE_WATCH:                       # صفحة كنا بنراقبها واختفت من كروم = اتقفلت
        with page_lock:
            gone = [(k, st["name"]) for k, st in page_state.items()
                    if k not in ("flap", "chrome") and k not in present_ids and not (st["problem"] or "").startswith("closed")]
            page_state.pop("chrome", None)
        for k, n in gone:
            page_report(k, n, "closed")
    return all_rows


# ======================= استخراج الاسم (FTTS / LR + الرقم) =======================
_SITE_ID_RE = re.compile(r"^[A-Za-z]?\d{4}$")


def _alias_text(line):
    m = re.search(r"Alias=(.*?)(?:\s+If\s+Memo|\s*$)", line or "")
    return m.group(1).strip() if m else ""


def _ftts_site_id(line):
    """رقم السايت = حرف اختياري + 4 ارقام بالظبط (A6731 / 4197). اي رقم تاني (زي 015001) بيتتجاهل."""
    tails, heads = [], []
    alias = _alias_text(line)
    fa = re.search(r"FTTS", alias, re.IGNORECASE)
    if fa:
        tails.append(alias[fa.end():])
        heads.append(alias[:fa.start()])
    f = re.search(r"FTTS", line, re.IGNORECASE)
    if f:
        tails.append(re.match(r"\S*", line[f.end():]).group(0))
    for t in tails:                       # بعد كلمة FTTS
        for tok in re.split(r"[^A-Za-z0-9]+", t):
            if _SITE_ID_RE.match(tok) and not tok.upper().startswith("H"):
                return tok.upper()
    for h in heads:                       # قبلها (زي To_3858_POC3_FTTS_015001)
        for tok in reversed(re.split(r"[^A-Za-z0-9]+", h)):
            if _SITE_ID_RE.match(tok) and not tok.upper().startswith("H"):
                return tok.upper()
    # اول حاجة في اسم الجهاز (Alarm Source): بنتجاهل الاوقات، وكود الهاب مش رقم سايت
    clean = TS_RE.sub(" ", line)
    for m in re.finditer(r"\|\s*([A-Za-z]?\d{4})(?=[-_])", clean):
        tok = m.group(1).upper()
        if not tok.startswith("H"):
            return tok
    return None


def extract_label(line):
    """FTTS A6731 / FTTS 4197 / LR356. الـ FTTS من غير رقم صح (حرف اختياري + 4 ارقام) بيتتجاهل."""
    found = []
    f = re.search(r"FTTS", line, re.IGNORECASE)
    if f:
        sid = _ftts_site_id(line)
        if sid:
            found.append((f.start(), f"FTTS {sid}"))
    m = re.search(r"LR\d+", line, re.IGNORECASE)
    if m:
        found.append((m.start(), m.group(0).upper()))
    if not found:
        return None
    return min(found)[1]


def last_occurred(line):
    """اول وقت في الصف = عمود Last Occurred."""
    m = TS_RE.search(line or "")
    if not m:
        return None
    try:
        return datetime.strptime(m.group(0), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def row_side(line):
    """الصف جاي من جهاز الهاب (HJ9916-... / H4155-...) ولا من جهاز السايت (J1375-... / 4197-...). None لو مش واضح."""
    text = re.sub(r"Alias=.*?(?=\s+If\s+Memo|\s*$)", " ", _clean_row(line or ""))
    for cell in text.split("|"):
        m = re.match(r"\s*([A-Za-z]{0,2}\d{4})[-_]", cell)
        if m:
            return "hub" if re.fullmatch(_HUB_CODE, m.group(1).upper()) else "site"
    return "hub" if _DEV_RE.search(text) else None


_ORD_PREFIX_RE = re.compile(r"(?<![A-Za-z0-9])([1-9])(?:st|nd|rd|th)[_\- ]*FTTS", re.IGNORECASE)


def alias_link_ord(line, site=""):
    """رقم اللينك من اسم الـ alarm: 1st_FTTS_K3296 / 2nd_FTTS_K3296 او FTTS_5730_2. None لو مفيش."""
    text = _alias_text(line) or line or ""
    m = _ORD_PREFIX_RE.search(text)
    if m:
        return int(m.group(1))
    if site:
        m = re.search(r"(?<![A-Za-z0-9])" + re.escape(site) + r"[_\- ]+([1-9])(?![A-Za-z0-9])", text, re.IGNORECASE)
        if m:
            return int(m.group(1))
    return None


def row_link(line, site=""):
    """(الجهاز, البورت, رقم اللينك الصريح): الجهاز من Alarm Source والبورت من If Name=..."""
    dev = ""
    for cell in _clean_row(line or "").split("|"):
        m = re.match(r"\s*([A-Za-z]{0,2}\d{4}[-_]\S+)", cell)
        if m:
            dev = m.group(1).upper()
            break
    pm = re.search(r"If\s+Name=(\S+)", line or "")
    port = pm.group(1) if pm else ""
    if re.match(r"(?i)(tunnel|loop|vlan|null|pw|mpls|trunk|eth-trunk)", port):   # مش بورت فيزيكال = مش لينك تاني
        port = ""
    return dev, port, alias_link_ord(line, site)


def _nat(text):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", text)]


def ftts_link_ords(rows):
    """rows = [(side, device, port, ord)]. لو نفس الجهاز (نفس الاسم) طالع alarm على اكتر من بورت = اكتر من لينك واقع.
    بيرجع ارقام اللينكات الواقعة [1, 2] (من 1st/2nd في الاسم لو موجودة، غير كده بالترتيب)،
    وفاضي لو لينك واحد من غير رقم صريح."""
    groups = {}
    for side, dev, port, o in rows or []:
        groups.setdefault((side == "hub", dev), []).append((port, o))
    if not groups:
        return []
    (_, _), grp = max(groups.items(), key=lambda kv: (len({p for p, _ in kv[1] if p}), kv[0][0]))
    ports = sorted({p for p, _ in grp if p}, key=_nat)
    ordmap = {}
    for p, o in grp:
        if o and p and p not in ordmap:
            ordmap[p] = o
    if not ports:
        return sorted({o for _, o in grp if o})
    used, nxt, res = set(ordmap.values()), 1, []
    for p in ports:
        if p in ordmap:
            res.append(ordmap[p])
        else:
            while nxt in used:
                nxt += 1
            res.append(nxt)
            used.add(nxt)
    if len(ports) == 1 and not ordmap:
        return []
    return sorted(set(res))


def ords_text(ords):
    """[1, 2] -> '1st & 2nd' / [1, 2, 3] -> '1st, 2nd & 3rd'."""
    w = [f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}" for n in (ords or [])]
    if len(w) <= 1:
        return "".join(w)
    return ", ".join(w[:-1]) + " & " + w[-1]


_TUNNEL_IF_RE = re.compile(r"If\s+Name=Tunnel", re.IGNORECASE)


def is_tunnel_label(label):
    return label.endswith(" Tunnel down")


def tunnel_label(line):
    """'BS Tunnel down' لو الصف tunnel رايح لـ MTX (Alias=To_BS_POC13...)، غير كده فاضي."""
    if not TUNNEL_ALERTS or not _TUNNEL_IF_RE.search(line or ""):
        return ""
    alias = _alias_text(line) or ""
    m = re.search(r"(?<![A-Za-z0-9])to[_\- ]+(.+)", alias, re.IGNORECASE)
    mtx = _find_mtx(m.group(1) if m else alias)
    return f"{mtx.split()[0]} Tunnel down" if mtx else ""


def row_node(line):
    """(نوع الجهاز, اسمه): hub (HJ9916-...) / site (J1375-...) / mtx (RMD-PTN_POC12... = حروف قبل -PTN) / ('', '')."""
    text = re.sub(r"Alias=.*?(?=\s+If\s+Memo|\s*$)", " ", _clean_row(line or ""))
    for cell in text.split("|"):
        m = re.match(r"\s*([A-Za-z]{0,2}\d{4})[-_]", cell)
        if m:
            code = m.group(1).upper()
            return ("hub" if re.fullmatch(_HUB_CODE, code) else "site"), code
        m = re.match(r"\s*([A-Za-z]{2,4}\d?)[-_]PTN(?![A-Za-z])", cell)
        if m:
            return "mtx", m.group(1).upper()
    return "", ""


place_display = {}      # مفتاح المكان -> الاسم زي ما اتكتب في الـ alarm (للعرض)
_place_hub_cache = {}   # اسم المكان -> كود الهاب من الشيت (عشان منحسبش كل مرة)


def _place_key(place):
    k = re.sub(r"[^a-z0-9]", "", (place or "").lower())
    return k[2:] if k.startswith(("el", "al")) and len(k) > 5 else k


def _place_hub(place):
    if place not in _place_hub_cache:
        _place_hub_cache[place] = hub_from_place(place)
    return _place_hub_cache[place]


def lr_group_keys(info, label=""):
    """(مفتاح الهاب, مفتاح الـ MTX) للتجميع:
    - اتسمع من الناحيتين (هاب + MTX) = تحت الهاب.
    - اتسمع من ناحية الهاب بس = تحت الهاب برضو.
    - اتسمع من ناحية الـ MTX بس = لو الهاب معروف للـ LR ده (اتعلم من صفوف الهاب) بيتجمع تحته؛ غير كده الهاب بيتطلع من اسم الـ alarm
      (To-Dallah-1G-LR1954) فكل الـ LR اللي تحت نفس الهاب بيتجمعوا مع بعض حتى لو رايحين لـ MTX مختلفة.
      ولو الهاب مش واضح بيتجمعوا تحت الـ MTX نفسه."""
    if not info:
        return "", ""
    hubs, mtxs, places = info["hubs"], info["mtxs"], info.get("places", set())
    if hubs:
        return "hub:" + sorted(hubs)[0], ""
    if mtxs:
        k1 = ""
        known = site_hub.get((label or "").upper(), "")      # الهاب اللي التول عارفه للـ LR ده (نفس اللي في الـ Direction)
        if known:
            k1 = "hub:" + known
        else:
            for place in sorted(places):
                code = _place_hub(place)
                if code:
                    k1 = "hub:" + code
                    break
                nk = _place_key(place)
                if nk:
                    place_display.setdefault(nk, place)
                    k1 = "place:" + nk
                    break
        return k1, "mtx:" + sorted(mtxs)[0]
    return "", ""


def group_name(g):
    kind, _, val = g.partition(":")
    if kind == "hub":
        return hub_label(val)
    if kind == "place":
        return place_display.get(val, val)
    return val


def parse_alarms(raw_rows, times=None, sides=None, links=None, lrinfo=None, ips=None):
    """بيرجع dict: label -> اول صف نصه. ولو اتبعت times بيملاه بـ label -> (اقدم) Last Occurred،
    ولو اتبعت sides بيملاه بـ label -> {"hub","site"} (الـ alarm ظهر من انهي ناحية)،
    ولو اتبعت links بيملاه بـ label -> [(side, device, port, ord)] (عشان نعرف لو اكتر من لينك واقع)."""
    alarms = {}
    tun_rows = []
    for text in raw_rows:
        if not TS_RE.search(text):
            continue
        line = " | ".join(p.strip() for p in text.replace("\t", "\n").split("\n") if p.strip())
        if ALARM_NAMES and not any(n.lower() in line.lower() for n in ALARM_NAMES):
            continue
        is_tun = TUNNEL_ALERTS and _TUNNEL_IF_RE.search(line)
        if KEYWORDS and not any(re.search(k, line, re.IGNORECASE) for k in KEYWORDS) and not is_tun:
            continue
        label = extract_label(line)
        if not label and is_tun:
            tun_rows.append(line)
            continue
        if label:
            alarms.setdefault(label, line)
            if sides is not None:
                sd = sides.setdefault(label, set())
                side = row_side(line)
                if not side and label.startswith("FTTS") and row_node(line)[0] == "mtx":
                    side = "hub"                  # FTTS رايح MTX: صف الـ MTX بيتعامل زي صف الهاب (SA / Node isolation / باور)
                if side:
                    sd.add(side)
            if ips is not None:
                ip_, nk = ROW_IP.get(text), row_node(line)[0]
                if ip_ and nk:
                    ips.setdefault(label, {}).setdefault(nk, ip_)
            if lrinfo is not None and label.startswith("LR"):
                kind, name = row_node(line)
                d = lrinfo.setdefault(label, {"hubs": set(), "mtxs": set(), "places": set(), "mtx_full": set()})
                if kind == "hub":
                    d["hubs"].add(name)
                    pm = re.search(r"If Name=(\S+)", line)
                    if pm:
                        d["hub_port"] = pm.group(1)          # بورت الـ LR على الهاب (للـ BFD بعد القيام)
                elif kind == "mtx":
                    d["mtxs"].add(name)
                    full = _mtx_from_source(line)
                    if full:
                        d["mtx_full"].add(full)          # CA5 POC11 (من اسم جهاز الـ MTX نفسه)
                    place = _alias_place(_alias_text(line))
                    if place:
                        d["places"].add(place)
            if links is not None and label.startswith("FTTS"):
                dev, port, o = row_link(line, label.split()[-1])
                links.setdefault(label, []).append((row_side(line), dev, port, o))
            ts = last_occurred(line)
            if times is not None and ts is not None:
                times[label] = min(times.get(label, ts), ts)
    if tun_rows:
        # tunnel واقع لوحده: لو الهاب/السايت بتاعه عليه FTTS او LR واقع يبقى متفسر بيه ومبيظهرش
        explained = set()
        for lab, ln in alarms.items():
            if lab.startswith("FTTS"):
                explained.add(lab.split()[-1].upper())
            hc = _hub_code_for(lab, ln)
            if hc:
                explained.add(hc.upper())
        for ln in tun_rows:
            tl = tunnel_label(ln)
            if not tl:
                continue
            dev = row_link(ln)[0]
            code = re.split(r"[-_]", dev)[0] if dev else ""
            if code and code in explained:
                continue
            alarms.setdefault(tl, ln)
            ts = last_occurred(ln)
            if times is not None and ts is not None:
                times[tl] = min(times.get(tl, ts), ts)
    return alarms


# ======================= الحالة =======================
# pending : واقع بس لسه معدّاش ALERT_AFTER_MINUTES (مش ظاهر في القايمة)، ولو اختفى بيتمسح والعداد يتصفر
# red     : ظاهر في القايمة، واقع ولسه موجود
# orange  : ظاهر في القايمة، اختفى وبيستنى RECOVER_CONFIRM_MINUTES يتأكد انه مش راجع
# green   : (في done) اتأكد انه اتصلح، مستني ✓
state_lock = threading.Lock()
entries = {}   # label -> {"state", "since", "absent_since", "alerted"}
MUTED_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nce_muted.json")
muted = set()        # labels اللي عملتلها Deactivate: مفيش عنها اي حاجة بتتبعت ولا بتظهر كتنبيه
muted_view = {}      # label -> {"since", "line", "sides", "ords"}: بتفضل معتبرة واقعة لحد ما تدوس Activate


def _load_muted():
    try:
        with open(MUTED_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return
    if isinstance(data, list):
        data = {l: {} for l in data}
    for l, d in data.items():
        try:
            since = datetime.fromisoformat(d["since"])
        except Exception:
            since = datetime.now()
        muted.add(l)
        muted_view[l] = {"since": since, "line": d.get("line", ""), "sides": d.get("sides", []), "ords": d.get("ords", []),
                         "down_text": d.get("down_text", "")}


_load_muted()
up_store = {}       # label -> {"text", "sent"}  تمب الـ Up (برضو بيتبعت بس لما تدوس Send)
report_store = {}   # label -> {"text": التمب, "sent": اتبعت ولا لأ}  (الـ Down بيتبعت بس لما تدوس Send)
# ======================= Utilization (SSH واحدة واحدة عن طريق nce_api_ssh) =======================
current_ips = {}      # label -> {"site"/"hub": ip}
util_store = {}       # label -> {"val": float|None}   (موجود = خلص، حتى لو فاضي)
util_q = queue.Queue()
site_ips = {}       # label -> IP السايت (للـ Up بتاع FTTS الواقع عادي)
hub_ips = {}        # label -> IP الهاب (بنحفظه عشان لما يقوم ويختفي من المونيتر نقدر نجيب الـ Utilization بتاع الـ Up)
util_queued = set()   # اللي في الطابور او شغال عليه دلوقتي
UTIL_API_WAIT = 90     # ثواني نستنى فيها الـ API يجهز (بيلقط طلب من الصفحة ويقلده) قبل ما نسيب الـ Utilization فاضي
util_boot = {"on": False, "wait": False, "scanned": False, "t0": 0, "retry": False, "backfill": False}   # wait: اول تشغيل، مفيش alarm يظهر لحد ما كل الـ utilization يجهز


def util_blank_why(label):
    """سبب إن الـ Utilization فاضية في التمب (للـ cmd بس)."""
    if not label.startswith(("FTTS", "LR")):
        return ""
    if not SSH_ENABLED["v"]:
        return "SSH switch is OFF"
    st = util_store.get(label)
    return "no attempt recorded" if st is None else (st.get("why") or "attempt failed")


def util_text(label):
    v = util_store.get(label, {}).get("val")
    return "" if v is None else f"{v:.2f}%"


def set_util_line(text, val):
    new = "Utilization:" if val is None else f"Utilization: {val:.2f}%"
    return re.sub(r"(?m)^Utilization:.*$", new, text)


def util_up_request(label, sides=None):
    if not SSH_ENABLED["v"]:
        return False                     # SSH مقفول
    """Up: LR و FTTS الواقع باور (الهاب بس شافه) = من IP الهاب. FTTS الواقع عادي (الهاب والسايت) = من IP السايت (لو مش محفوظ الهاب).
    بيرجّع True لو اتحط في الطابور. من غير lock (بيتنادى جوه update_entries)."""
    ip = hub_ips.get(label)
    if label.startswith("FTTS") and "site" in set(sides or ()):
        ip = site_ips.get(label) or ip
    if not (UTIL_ENABLED and util_boot["on"] and ip and label.startswith(("FTTS", "LR"))):
        return False
    kind = "LR" if label.startswith("LR") else "FTTS"
    util_queued.add("up:" + label)
    util_q.put((label, ip, kind, label[2:] if kind == "LR" else None, "up", label.split()[-1]))
    return True


LR_CHECK_RETRY = 60       # ثواني بين كل محاولة فحص تونل/BFD لو لسه down
lr_saved = {}             # label -> {"mtxs": [...], "port": "GigabitEthernet0/11/0"} (محفوظ لحد ما التمب يخلص)
lr_chk = {}               # label -> {"state": queued|ok|fail, "note": "tunnel down"/"bfd down", "t": وقت اخر فحص}


def lr_check_gate(label, e):
    """LR قام ومعدّى وقت التأكيد: True = نكمّل ونحوّله اخضر. False = استنى (الفحص في الطابور / تونل او BFD لسه down)."""
    if not label.startswith("LR") or e.get("group") or not SSH_ENABLED["v"] or not util_boot["on"]:
        return True
    c = lr_chk.get(label)
    if c and c["state"] == "ok":
        return True
    if c and c["state"] == "queued":
        return False
    if c and c["state"] == "fail" and time.time() - c["t"] < LR_CHECK_RETRY:
        return False
    sv, ip = lr_saved.get(label, {}), hub_ips.get(label)
    if not ip or not (sv.get("mtxs") or sv.get("port")):
        lr_chk[label] = {"state": "ok", "note": "", "t": time.time()}      # مفيش IP هاب او بيانات: مش هنقدر نفحص، نكمّل زي الأول
        note(f"[check] {label}: no hub IP/port saved - skipping tunnel/BFD check")
        return True
    lr_chk[label] = {"state": "queued", "note": c["note"] if c else "", "t": time.time()}
    util_queued.add("chk:" + label)
    util_q.put((label, ip, "LR", label[2:], "check", {"mtxs": sv.get("mtxs", []), "port": sv.get("port", "")}))
    return False


def ftts_power(label):
    """FTTS واقع باور = الـ alarm ظهر من ناحية الهاب بس (نفس تعريف الكود الأصلي: SA Yes). لو الجوانب مجهولة او السايت ظاهر = مش باور."""
    if not label.startswith("FTTS"):
        return False
    sd = current_sides.get(label, ())
    return "hub" in sd and "site" not in sd


def util_ready(label):
    if not util_boot["on"] or not SSH_ENABLED["v"]:
        return True
    if util_boot["wait"]:
        return False
    if ftts_power(label):
        return True                      # FTTS واقع باور: مفيش SSH، التمب يطلع على طول
    return (not label.startswith(("FTTS", "LR"))) or label in util_store


def util_schedule(now):
    if not SSH_ENABLED["v"]:
        return
    lead = (ALERT_AFTER_MINUTES - UTIL_LEAD_MINUTES) * 60
    msgs = []
    retry = False
    with state_lock:
        if util_boot["backfill"]:                        # SSH اتفتح تاني: دوّر على التمبات اللي لسه ماتبعتش ومن غير Utilization وهات لها
            util_boot["backfill"] = False
            empty = re.compile(r"(?m)^Utilization:\s*$")
            for lb, r in list(report_store.items()):     # Down
                if not r["sent"] and lb.startswith(("FTTS", "LR")) and lb in entries and empty.search(r["text"]):
                    util_store.pop(lb, None)             # الـ loop اللي فوق/الجاي هيحطه في الطابور
            for lb, r in list(up_store.items()):         # Up
                if not r["sent"] and not r.get("util_wait") and empty.search(r["text"]) and util_up_request(lb, r.get("sides")):
                    r["util_wait"] = True
        for label, e in entries.items():
            if label in util_store or label in util_queued or not label.startswith(("FTTS", "LR")):
                continue
            if e["state"] not in ("pending", "red") or label not in current_lines or (now - e["since"]).total_seconds() < lead:
                continue
            r_ = report_store.get(label)
            if r_ is not None and r_["sent"]:
                continue                 # التمب اتبعت خلاص: مش هنجيب له Utilization
            if ftts_power(label):
                util_store[label] = {"val": None, "why": "FTTS power (hub row only) - no SSH by design"}
                msgs.append(f"[util] {label}: power (hub row only) - no SSH, template goes out as power | sides: {sorted(current_sides.get(label, ()))}")
                continue
            kind = "LR" if label.startswith("LR") else "FTTS"
            need_ = "hub" if kind == "LR" else "site"
            ip = None if e.get("group") else (current_ips.get(label, {}).get("hub" if kind == "LR" else "site")
                                              or (hub_ips if kind == "LR" else site_ips).get(label))     # آخر IP اتحفظ
            if not ip and not e.get("group") and ROW_SRC["api"] == 0 and time.time() - util_boot["t0"] < UTIL_API_WAIT:
                retry = True                 # الـ API لسه مجهزش (الصفوف من الشاشة): نحاول في الفحص الجاي مش نقفل blank
                continue
            if not ip:
                util_store[label] = {"val": None, "why": "grouped LR" if e.get("group") else f"no {need_} IP (rows seen only from {sorted(current_ips.get(label, {}))})"}
                seen = sorted(current_ips.get(label, {}))          # الجوانب اللي اتشاف لها IP (hub / site / mtx)
                need = "hub" if kind == "LR" else "site"
                why = ("grouped" if e.get("group") else
                       f"no {need} row (FTTS: power?)" if ftts_power(label) else
                       f"needs the {need} row's IP but rows were seen only from {seen}" if seen else
                       "no 'address' in the rows (read from screen, not API?)")
                msgs.append(f"[util] {label}: no IP -> blank | {why} | IPs: {current_ips.get(label, {})} | tabs read from API={ROW_SRC['api']} / screen only={ROW_SRC['dom']} | API why: {_API_WHY['v'] or '-'}")
                continue
            util_queued.add(label)
            util_q.put((label, ip, kind, label[2:] if kind == "LR" else None, "down", None))
        for d_ in (hub_ips, site_ips, lr_saved, lr_chk):
            for lb in list(d_):
                if lb not in entries and lb not in done:
                    d_.pop(lb, None)
        for lb in list(util_store):
            if lb not in entries and lb not in util_queued:
                util_store.pop(lb, None)
        util_boot["scanned"] = True
        util_boot["retry"] = retry
        if util_boot["wait"] and not util_queued and not retry:
            util_boot["wait"] = False
    for m in msgs:
        note(m)


def util_worker():
    while True:
        label, ip, kind, no, mode, site = util_q.get()
        val, aborted = None, False
        try:
            note(f"[util] {label}: SSH to {ip} ({kind}, {mode.upper()})...")
            if mode == "check":
                res = lr_up_check(ip, no, site["mtxs"], site["port"]) if SSH_ENABLED["v"] else None
                with state_lock:
                    if res is None:
                        lr_chk[label] = {"state": "ok", "note": "", "t": time.time()}       # الفحص ماتمش (SSH فشل/اتقفل): نكمّل
                    else:
                        lr_chk[label] = {"state": "ok" if res["ok"] else "fail", "note": res["note"], "t": time.time()}
                    util_queued.discard("chk:" + label)
                note(f"[check] {label}: " + ("could not check (SSH) - continuing" if res is None else ("OK - tunnel & BFD up" if res["ok"] else res["note"] + " - stays orange, retry in %ds" % LR_CHECK_RETRY)))
                continue
            val = get_utilization(ip, kind, no, mode, site) if SSH_ENABLED["v"] else None
            aborted = val is None and not SSH_ENABLED["v"]       # السويتش اتقفل في النص: الجلسة اتقفلت، والجلب هيتعاد لما SSH يتفتح
        except BaseException as ex:
            log(f"[util] {label}: {ex!r}")
        with state_lock:
            if mode == "up":
                r = up_store.get(label)
                if r is not None:
                    r["text"] = set_util_line(r["text"], val)
                    r.pop("util_wait", None)
                util_queued.discard("up:" + label)
                if not aborted:
                    hub_ips.pop(label, None)             # تمب الـ Up جهز = الـ IP يتمسح
                    site_ips.pop(label, None)
            else:
                if not aborted:
                    util_store[label] = {"val": val, "why": "" if val is not None else "SSH ran but no value (login failed / command error / no matching port)"}
                util_queued.discard(label)
                r = report_store.get(label)
                if r is not None and not r["sent"] and r["text"] == r.get("auto") and val is not None:
                    r["text"] = r["auto"] = set_util_line(r["text"], val)      # التمب جاهز ولسه ماتبعتش: حط الـ Utilization فيه
            if util_boot["wait"] and util_boot["scanned"] and not util_queued and not util_boot["retry"]:
                util_boot["wait"] = False
        note(f"[util] {label} ({ip}) {mode.upper()}: {'-' if val is None else f'{val:.2f}%'}")


flap = {}      # label -> {"cycles", "last_up", "held", "standing"}   (عداد الـ flapping لكل FTTS/LR)
done = {}      # label -> {"since", "recovered_at", "down_secs"}   (الاخضر)


def update_entries(current_labels, now, startup=False):
    """بيحدّث الحالات، ويرجع [(دقايق, label, وقت_الوقوع)] للي لسه داخل القايمة دلوقتي.
    وكمان بيبعت ريبورت Slack: Down لما يبقى أحمر، Up لما يتأكد إنه اتصلح."""
    alert_s = ALERT_AFTER_MINUTES * 60
    recover_s = RECOVER_CONFIRM_MINUTES * 60
    new_alerts = []
    with state_lock:
        for lb in list(muted):                       # المتعطلين: مفيش state ولا تنبيه ولا Slack
            _purge_label(lb)
        for label in current_labels:
            e = entries.get(label)
            if e is None:
                since = now
                if startup:             # اول فتحة للتول: بنعد من وقت الوقوع الفعلي، فاللي واقع من اكتر من 5 دقايق بيدخل القايمة على طول
                    t0 = current_times.get(label)
                    if t0 and t0 < now:
                        since = t0
                entries[label] = {"state": "pending", "since": since, "absent_since": None, "alerted": False,
                                  "down_sent": False}
            elif e["absent_since"] is not None:     # (احمر/برتقاني) رجع قبل ما يخلص وقت التأكيد
                e["absent_since"] = None
                if e["state"] == "orange":
                    lr_chk.pop(label, None)
                    e["state"] = "red"
                    e["since"] = now            # رجع قبل ما يتأكد = العداد بيتصفر ويبدأ من الاول

        # تجميع: GROUP_MIN LR او اكتر وقعوا مع بعض تحت نفس الهاب (حتى لو رايحين لـ MTX مختلفة) = صف واحد من غير ريبورت Slack.
        # اللي مالقاش هاب مشترك بيتجمع تحت الـ MTX لو GROUP_MIN منهم على نفس الـ MTX.
        cand = ({}, {})
        for label, e in entries.items():
            if not label.startswith("LR"):
                continue
            if label in current_labels:
                info = current_lr.get(label)
                k1, k2 = lr_group_keys(info, label)
                if k1 or k2:
                    e["gkeys"] = (k1, k2)
                if info and info.get("mtxs"):
                    e["gmtx"] = sorted(info["mtxs"])[0]
                t0 = current_times.get(label) or e["since"]
                e["gtime"] = min(e.get("gtime") or t0, t0)
            if e.get("gkeys") and e.get("gtime"):
                for lvl in (0, 1):
                    if e["gkeys"][lvl]:
                        cand[lvl].setdefault(e["gkeys"][lvl], []).append((e["gtime"], label))
        for k, items in cand[0].items():          # تجميع تحت نفس الهاب بس (من غير نافذة وقت، ومن غير تجميع تحت الـ MTX)
            members = [lab for t, lab in items if entries[lab].get("group") in (None, "", k)]
            if len(members) >= GROUP_MIN:
                for lab in members:
                    entries[lab]["group"] = k

        for label, e in list(entries.items()):
            if label in current_labels:
                if e["state"] == "pending" and (now - e["since"]).total_seconds() >= alert_s and util_ready(label):
                    e["state"] = "red"
                    e["alerted"] = True
                    done.pop(label, None)           # الاخضر القديم يتشال لما الجديد يدخل القايمة
                    e["down_time"] = current_times.get(label) or e["since"]     # نفس Down Time اللي في التمب
                    mins = max(0.0, (now - e["down_time"]).total_seconds() / 60)
                    if e.get("group"):              # تنبيه واحد للمجموعة كلها
                        if e["group"] not in group_alerted:
                            group_alerted.add(e["group"])
                            new_alerts.append((mins, group_name(e["group"]), e["down_time"]))
                    else:
                        new_alerts.append((mins, label, e["down_time"]))
            else:
                if e["state"] == "pending":         # قام قبل ما يثبت = العداد يتصفر ويعد من الاول لو وقع تاني
                    if label in flap:               # (وقع لحظة وهو في فترة flapping: بنعد الساعة من دلوقتي)
                        flap[label]["last_up"] = now
                    del entries[label]
                    continue
                if e["absent_since"] is None:
                    e["absent_since"] = now
                if e["state"] == "red":
                    e["state"] = "orange"
                if (now - e["absent_since"]).total_seconds() >= recover_s:
                    if e["state"] in ("orange", "red") and not lr_check_gate(label, e):
                        continue                  # LR: التونل او BFD لسه down (او الفحص شغال): يفضل برتقاني
                    if e["state"] in ("orange", "red"):
                        lr_chk.pop(label, None)
                        dt0 = e.get("down_time") or e["since"]
                        up_at = e["absent_since"]       # وقت القيام الفعلي (اول فحص لقاه اختفى) مش بعد الـ stability
                        done[label] = {"since": dt0, "recovered_at": up_at, "group": e.get("group"), "mtx": e.get("gmtx", ""),
                                       "down_secs": max(0.0, (e["absent_since"] - dt0).total_seconds())}
                        if e.get("down_sent") and label in report_store:      # بيتعمل Up لأي alarm قام (حتى لو الـ Down ماتبعتش)
                            h = flap.setdefault(label, {"cycles": 0, "last_up": None, "held": False, "standing": None})
                            h["last_up"] = up_at
                            if FLAP_HOLD and (e.get("suppressed") or h["cycles"] >= FLAP_LIMIT):
                                h["held"] = True    # بيفلاب: التمب الواقعة بتفضل ومنبعتش Up دلوقتي
                                note(f"[flap] {label}: Up not sent - Down stays until it is stable for {FLAP_QUIET_MINUTES} min")
                            else:
                                base = report_store.get(label, {}).get("text")      # تمب الـ Down (بتعديلاتك)
                                up_store[label] = {"text": up_from_down(base, up_at) if base else
                                                   build_report("up", label, e.get("down_time", e["since"]), up_at,
                                                                e.get("line", ""), e.get("sides"), e.get("ords")),
                                                   "sent": False}
                                qd = util_up_request(label, e.get("sides"))          # Up: Utilization من الهاب (الـ Utilization القديم بتاع الـ Down بيتشال)
                                up_store[label]["text"] = set_util_line(up_store[label]["text"], None)
                                up_store[label]["sides"] = set(e.get("sides") or ())
                                if not qd and SSH_ENABLED["v"]:
                                    hub_ips.pop(label, None)         # SSH مفتوح ومفيش جلب هيحصل = الـ IP يتمسح (لو SSH مقفول بنحتفظ بيه لحد ما يتفتح)
                                    site_ips.pop(label, None)
                                if qd:
                                    up_store[label]["util_wait"] = True      # زرار Send مش بيظهر لحد ما الـ Utilization يجهز
                                note(f"[report] {label}: Up ready" + (" - waiting for Utilization (SSH)" if qd else "") + " - press Send to post it to Slack")
                        else:
                            note(f"[report] {label}: recovered - no Up template (no Down template was ever built for it)")
                    del entries[label]              # (pending غاب 5 دقايق = اتنسى)
        # مجموعة عضو فيها قام قبل ما يثبت فنقصت عن GROUP_MIN: اللي لسه pending بيرجع لوحده ويتبعتله تمب عادي
        gcount = {}
        for e in entries.values():
            if e.get("group"):
                gcount[e["group"]] = gcount.get(e["group"], 0) + 1
        for lb2, e in entries.items():
            if e.get("group") and e["state"] in ("pending", "red") and gcount.get(e["group"], 0) < GROUP_MIN:
                del e["group"]                   # مجموعة فيها اقل من GROUP_MIN: العضو بيرجع لوحده ويتعمل له تمب عادي
                e.pop("group_noted", None)
                util_store.pop(lb2, None)        # كان متعلّم blank وهو في المجموعة من غير محاولة: لازم نحاول نجيب الـ Utilization قبل التمب
        # ريبورت Down: مبيتبعتش غير لما الهاب يتعرف (بيحاول تاني كل فحص)
        for label, e in entries.items():
            if e.get("group") and e["state"] == "red" and not e.get("group_noted"):
                e["group_noted"] = True
                note(f"[group] {label}: part of {group_name(e['group'])} - no Slack report")
            if e["state"] == "red" and label in current_labels and not e.get("down_sent") and not is_tunnel_label(label) \
                    and not e.get("group") and util_ready(label):            # التمب مايطلعش غير لما الـ Utilization يجهز (او يتجرب ويفشل، او باور)
                line = current_lines.get(label, e.get("line", ""))
                if report_ready(label, line) or not HOLD_FOR_DIRECTION:
                    e["line"] = line
                    e["sides"] = set(current_sides.get(label, ()))     # الـ Up هيستخدم نفس الجوانب
                    e["ords"] = ftts_link_ords(current_links.get(label, []))   # اللينكات الواقعة 1st / 2nd ...
                    h = flap.setdefault(label, {"cycles": 0, "last_up": None, "held": False, "standing": None})
                    if h["held"]:
                        e["suppressed"] = True      # بيفلاب: فيه Down واقفة في Slack اصلا
                        note(f"[flap] {label}: Down not sent (flapping) - the standing Down stays")
                    else:
                        report_store[label] = {"text": build_report("down", label, e.get("down_time", e["since"]), None, line,
                                                                    e["sides"], e["ords"], util_text(label)), "sent": False}
                        report_store[label]["auto"] = report_store[label]["text"]
                        report_store[label]["t"] = time.time()
                        e["down_missing"] = not report_ready(label, line)      # اتعمل ناقص (الهاب/MTX لسه مش لاقيينه)
                        note(f"[report] {label}: ready - press Send to post it to Slack" + (f"   | Utilization blank: {util_blank_why(label)}" if not util_text(label) and label.startswith(("FTTS", "LR")) else ""))
                        h["cycles"] += 1
                        h["standing"] = {"down_time": e.get("down_time", e["since"]), "line": line,
                                         "sides": e["sides"], "ords": e["ords"]}
                    e["down_sent"] = True
                elif not e.get("hold_noted"):
                    e["hold_noted"] = True
                    note(f"[hold] {label}: hub not found yet - Slack report waits")
            if e["state"] == "red" and e.get("down_missing") and label in current_labels and label in report_store:
                line = current_lines.get(label, e.get("line", ""))
                if report_ready(label, line):                                   # الجزء الناقص اتلاقى
                    r = report_store[label]
                    if not r["sent"] and r["text"] == r.get("auto"):            # لسه ماتبعتش ومتعدلتش بإيدك
                        e["line"] = line
                        e["sides"] = set(current_sides.get(label, ()))
                        r["text"] = r["auto"] = build_report("down", label, e.get("down_time", e["since"]), None, line,
                                                             e["sides"], e["ords"], util_text(label))
                        note(f"[report] {label}: missing part found - template updated")
                    e["down_missing"] = False
        # فترة هدوء كاملة (مش ظاهر خالص) = لو كان بيفلاب نبعت الـ Up الحقيقي ونصفّر العداد
        for label, h in list(flap.items()):
            lu = h.get("last_up")
            if label in entries or lu is None or (now - lu).total_seconds() < FLAP_QUIET_MINUTES * 60:
                continue
            st = h.get("standing")
            if h.get("held") and st:
                slack_q.put(build_report("up", label, st["down_time"], lu, st["line"], st["sides"], st["ords"]))
                note(f"[flap] {label}: stable for {FLAP_QUIET_MINUTES} min - Up sent")
            del flap[label]
        for lb in list(report_store):                # امسح تمب اللي مبقاش موجود
            if lb not in entries:
                report_store.pop(lb, None)
        for lb in list(up_store):
            if lb not in done:
                up_store.pop(lb, None)
        for gk in list(group_alerted):              # المجموعة خلصت = نسيبها لو وقعت تاني تنبه من جديد
            if not any(e.get("group") == gk for e in entries.values()):
                group_alerted.discard(gk)
    return new_alerts


def _save_muted():
    try:
        data = {l: {"since": d["since"].isoformat(timespec="seconds"), "line": d.get("line", ""),
                    "sides": list(d.get("sides", [])), "ords": list(d.get("ords", [])),
                    "down_text": d.get("down_text", "")} for l, d in muted_view.items()}
        with open(MUTED_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    except Exception as e:
        log("Could not save", MUTED_FILE, e)


def _purge_label(label):
    for d in (entries, done, report_store, up_store, flap):
        d.pop(label, None)


def set_muted(label, on):
    """Deactivate / Activate لـ FTTS او LR.
    Deactivate: بيفضل معتبر واقع (في تاب Deactivated) ومفيش عنه حاجة بتتبعت.
    Activate: لو لسه واقع بيرجع يتراقب عادي، ولو قام وهو معطل بيتعمله تمب Up بوقت Up فاضي."""
    now = datetime.now()
    with state_lock:
        if on:
            e = entries.get(label)
            d = done.get(label)
            since = (e.get("down_time") or e["since"]) if e else (d["since"] if d else now)
            muted.add(label)
            muted_view[label] = {"since": since, "line": current_lines.get(label, ""),
                                 "sides": sorted(current_sides.get(label, ())),
                                 "ords": list(ftts_link_ords(current_links.get(label, []))),
                                 "down_text": report_store.get(label, {}).get("text", "")}
            _purge_label(label)
        else:
            muted.discard(label)
            d = muted_view.pop(label, None)
            if d is not None and label not in current_lines:
                since = d["since"]
                done[label] = {"since": since, "recovered_at": now, "group": None, "mtx": "",
                               "down_secs": max(0.0, (now - since).total_seconds())}
                dt = d.get("down_text")
                up_store[label] = {"text": up_from_down(dt, None) if dt else
                                   build_report("up", label, since, None, d.get("line", ""),
                                                set(d.get("sides", [])), d.get("ords", [])), "sent": False}
    _save_muted()
    note(f"[mute] {label}: {'deactivated - nothing will be sent' if on else 'activated again'}")


def send_report(label, kind="down", auto=False):
    """بيبعت التمب على Slack (مرة واحدة). kind: down او up."""
    with state_lock:
        r = (up_store if kind == "up" else report_store).get(label)
        if not r or r["sent"] or r.get("util_wait"):
            return False
        r["sent"] = True
    slack_q.put(r["text"])
    note(f"[Slack] {label}: {kind.upper()} report sent ({'automatic' if auto else 'Send button'})")
    return True


def auto_send_tick():
    """Automatic: يبعت كل تمب جاهز (Down: مكتمل او عدّت عليه AUTO_MISSING_WAIT ثانية، Up: الـ Utilization جهز)."""
    if not AUTO_SEND["v"]:
        return
    todo = []
    with state_lock:
        for lb, r in list(report_store.items()):
            e = entries.get(lb) or {}
            if not r["sent"] and not r.get("util_wait") and (not e.get("down_missing") or time.time() - r.get("t", 0) > AUTO_MISSING_WAIT):
                todo.append((lb, "down"))
        for lb, r in list(up_store.items()):
            if not r["sent"] and not r.get("util_wait"):
                todo.append((lb, "up"))
    for lb, k in todo:
        send_report(lb, k, auto=True)


def dismiss(label):
    """الاخضر بس هو اللي بيتشال. الاحمر والبرتقاني مينفعش."""
    with state_lock:
        if done.pop(label, None) is not None:
            return
        for l, d in list(done.items()):             # صف مجموعة: بيشيل كل الـ LR الاخضر اللي تحته
            if d.get("group") and group_name(d["group"]) == label:
                done.pop(l, None)


def _group_item(g, members):
    st = "red" if any(i["state"] == "red" for _, i in members) else \
         "orange" if any(i["state"] == "orange" for _, i in members) else "green"
    ors = [i["absent_since"] for _, i in members if i["state"] == "orange" and i["absent_since"]]
    info = {"state": st, "since": min(i["since"] for _, i in members),
            "absent_since": max(ors) if ors else None,
            "down_secs": max((i.get("down_secs") or 0) for _, i in members),
            "members": [(l, i["state"], i["since"], i.get("mtx", "")) for l, i in sorted(members, key=lambda m: m[1]["since"])]}
    if st == "green":
        info["recovered_at"] = max(i["recovered_at"] for _, i in members)
    return group_name(g), info


def visible_items():
    """القايمة اللي بتظهر في البوكس: [(label, info)] مرتبة بوقت الوقوع: الاحدث (اللي لسه واقع) فوق والاقدم تحت.
    الـ LR المجمّعين (تحت هاب/MTX) بيظهروا صف واحد باسم الهاب/الـ MTX وفيه info["members"]."""
    out, groups = [], {}
    with state_lock:
        for label, e in entries.items():
            if e["state"] in ("red", "orange"):
                info = {"state": e["state"], "since": e.get("down_time") or e["since"],
                        "absent_since": e["absent_since"], "down_secs": 0, "mtx": e.get("gmtx", "")}
                (groups.setdefault(e["group"], []) if e.get("group") else out).append((label, info))
        for label, d in done.items():
            info = {"state": "green", "since": d["since"], "absent_since": None,
                    "down_secs": d["down_secs"], "recovered_at": d["recovered_at"], "mtx": d.get("mtx", "")}
            (groups.setdefault(d["group"], []) if d.get("group") else out).append((label, info))
    for g, members in groups.items():
        out.append(_group_item(g, members))
    out.sort(key=lambda it: (it[1]["since"], it[0]), reverse=True)
    return out


def muted_items():
    """المتعطلين (Deactivated) الموجودين دلوقتي في الصفحة - بيتعرضوا في تاب لوحدهم."""
    with state_lock:
        out = [(l, {"state": "muted", "since": d["since"], "absent_since": None, "down_secs": 0, "mtx": ""})
               for l, d in muted_view.items()]
    out.sort(key=lambda it: (it[1]["since"], it[0]), reverse=True)
    return out


def fmt_clock(dt):
    """الساعة اللي وقع فيها (ولو مش النهارده بنزود التاريخ)."""
    if dt.date() == datetime.now().date():
        return f"{dt:%H:%M}"
    return f"{dt:%d/%m %H:%M}"


def _neon_mix(c1, c2, k):
    """يخلط لونين (k=0 الاول، k=1 التاني)."""
    a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02x%02x%02x" % tuple(int(x + (y - x) * k) for x, y in zip(a, b))


def round_rect(canvas, x1, y1, x2, y2, r, **kw):
    """مستطيل بحواف انسيابية على Canvas."""
    r = max(0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
    pts = [x1 + r, y1, x1 + r, y1, x2 - r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y1 + r,
           x2, y2 - r, x2, y2 - r, x2, y2, x2 - r, y2, x2 - r, y2, x1 + r, y2, x1 + r, y2,
           x1, y2, x1, y2 - r, x1, y2 - r, x1, y1 + r, x1, y1 + r, x1, y1]
    return canvas.create_polygon(pts, smooth=True, **kw)


def set_window_shape(win, diameter=None):
    """Clips the window to a real circle (Windows region). None = back to a normal rectangle.
    بدل حيلة اللون الشفاف اللي كانت بتسيب مربع فاتح حوالين الدايرة."""
    try:
        import ctypes
        win.update_idletasks()
        user32 = ctypes.windll.user32
        hwnd = user32.GetParent(win.winfo_id()) or win.winfo_id()
        if diameter is None:
            user32.SetWindowRgn(hwnd, None, True)
        else:
            rgn = ctypes.windll.gdi32.CreateEllipticRgn(0, 0, int(diameter), int(diameter))
            user32.SetWindowRgn(hwnd, rgn, True)
    except Exception:
        pass


def round_window(win):
    """بيخلي حواف النافذة نفسها مدورة (Windows 11). لو مش مدعوم بيتجاهل بهدوء."""
    try:
        import ctypes
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
        pref = ctypes.c_int(2)   # DWMWCP_ROUND
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(pref), ctypes.sizeof(pref))
    except Exception:
        pass


def draw_check(cv, cx, cy, color, width=3, tags=()):
    """علامة صح مرسومة بخطوط ناعمة الاطراف."""
    return cv.create_line(cx - 7, cy, cx - 2, cy + 6, cx + 8, cy - 6, width=width, fill=color,
                          capstyle="round", joinstyle="round", tags=tags)


def draw_cross(cv, cx, cy, size, color, width=2, tags=()):
    """علامة x مرسومة بخطوط ناعمة الاطراف."""
    cv.create_line(cx - size, cy - size, cx + size, cy + size, width=width, fill=color, capstyle="round", tags=tags)
    cv.create_line(cx - size, cy + size, cx + size, cy - size, width=width, fill=color, capstyle="round", tags=tags)


# ======================= رسم ناعم (anti-aliased) للايقونات والدايرة =======================
_KEY_RGB = (1, 2, 3)   # اللون اللي بيتحول لشفاف في الدايرة


def _hex_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def circle_in(cx, cy, r):
    r2 = r * r
    return lambda x, y: (x - cx) ** 2 + (y - cy) ** 2 <= r2


def seg_in(x1, y1, x2, y2, w):
    """خط بنهايات دايرية (round caps)."""
    hw2 = (w / 2) ** 2
    dx, dy = x2 - x1, y2 - y1
    L2 = dx * dx + dy * dy or 1e-9

    def f(x, y):
        t = max(0.0, min(1.0, ((x - x1) * dx + (y - y1) * dy) / L2))
        px, py = x1 + t * dx, y1 + t * dy
        return (x - px) ** 2 + (y - py) ** 2 <= hw2
    return f


def rrect_in(x0, y0, x1, y1, r):
    """مربع بحواف مدورة."""
    def f(x, y):
        if x < x0 or x > x1 or y < y0 or y > y1:
            return False
        cx = min(max(x, x0 + r), x1 - r)
        cy = min(max(y, y0 + r), y1 - r)
        return (x - cx) ** 2 + (y - cy) ** 2 <= r * r
    return f


def any_of(*fns):
    return lambda x, y: any(f(x, y) for f in fns)


def check_in(cx, cy, s=1.0, w=2.6):
    """علامة صح بخطين ناعمين."""
    return any_of(seg_in(cx - 6 * s, cy + 0.5 * s, cx - 2 * s, cy + 5 * s, w),
                  seg_in(cx - 2 * s, cy + 5 * s, cx + 6.5 * s, cy - 4.5 * s, w))


def render_icon(size, layers, background=_KEY_RGB, ss=4):
    """بيرسم الطبقات (من تحت لفوق) بعينات 4x4 لكل بكسل، فيطلع anti-aliasing حقيقي."""
    n = ss * ss
    rows = []
    for py in range(size):
        row = []
        for px in range(size):
            acc = [0, 0, 0]
            for sy in range(ss):
                for sx in range(ss):
                    x = px + (sx + 0.5) / ss
                    y = py + (sy + 0.5) / ss
                    c = background
                    for inside, rgb in layers:
                        if inside(x, y):
                            c = rgb
                    acc[0] += c[0]
                    acc[1] += c[1]
                    acc[2] += c[2]
            row.append(tuple(min(255, round(v / n)) for v in acc))
        rows.append(row)
    return rows


def png_bytes(size, rows):
    raw = bytearray()
    for row in rows:
        raw.append(0)
        for r, g, b in row:
            raw += bytes((r, g, b))

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
            + chunk(b"IEND", b""))


# ======================= ريبورت Slack =======================
slack_q = queue.Queue()
current_lines = {}   # label -> سطر الصف الكامل (عشان نطلع منه الـ Alias)
current_lr = {}      # label -> {"hubs": {...}, "mtxs": {...}}: الـ LR ظهر من ناحية انهي هاب / MTX (للتجميع)
group_alerted = set()   # المجموعات اللي اتنبه عليها (تنبيه واحد للمجموعة)
current_links = {}   # label -> [(side, device, port, ord)]: كل صف FTTS واقع (عشان نعرف اللينكات 1st/2nd)
current_sides = {}   # label -> {"hub","site"}: الـ alarm ظهر من ناحية الهاب / السايت / الاتنين
current_times = {}   # label -> Last Occurred من عمود الصفحة (بيتحط في Down Time)


def _report_time(dt):
    if dt is None:
        return ""
    return f"{dt:%d/%m/%Y} - {dt:%I:%M} {'AM' if dt.hour < 12 else 'PM'}"


def _report_name(label):
    m = re.match(r"LR(\d+)$", label)
    if m:
        return f"LR {m.group(1)}"
    return label


_MTX_BLACKLIST = {"FTTS", "LR", "PTN", "ATN", "HU", "VLR", "POC", "MTX", "TDM", "ATM", "DST",
                  "MPLS", "ETH", "MAC", "NE", "IP", "FAULT", "MEMO", "ADMINPW", "TO", "IF", "SW", "DCN", "LAN"}


site_hub = {}                       # مثلا J1375 -> HJ9916 (متعلم من صفوف جهاز الهاب)
hub_auto = {}                       # مثلا HJ9916 -> SHABRAMANT (متعلم من اسم جهاز الهاب في الـ NCE)
alias_hub = {}                      # اسم لينك الـ FTTS (متطبّع) -> كود الهاب: نفس الـ Alias بيظهر من الناحيتين (السايت والهاب)
hub_dev = {}                        # مثلا HJ9916 -> {اسم جهاز الهاب كامل زي ما ظهر في Alarm Source} (للمقارنة بأسماء الشيت)
_HUB_CODE = r"H[A-Z]?\d{4}"         # H4155 / HJ9916 / HK5542 ...
_HUB_RE = re.compile(r"(?<![A-Za-z0-9])(" + _HUB_CODE + r")(?![A-Za-z0-9])")
_DEV_RE = re.compile(r"(?<![A-Za-z0-9])(" + _HUB_CODE + r")-[^\s|]+")   # اسم جهاز الهاب كامل


def area_from_device(dev):
    """HJ9916-PTN_POC2_M14_SHABRAMANT_05312_HU-01 -> SHABRAMANT (الكلمات اللي بعد M14 لحد الرقم/HU/POC/M14 تاني)."""
    parts = dev.split("_")
    for i, p in enumerate(parts):
        if re.fullmatch(r"M\d+[A-Za-z]?", p):
            words = []
            for w in parts[i + 1:]:
                clean = re.sub(r"[^A-Za-z0-9]", "", w)
                if not words and re.fullmatch(r"(?i)POC\d*", clean):
                    continue                      # M14_POC2_Remaya
                if not clean or clean.isdigit() or re.fullmatch(r"(?i)HU\d*|POC\d*|M\d+[A-Z]?", clean):
                    break
                words.append(clean)
            return " ".join(words)
    return ""


def _clean_hub_name(n):
    """بيمسح POC والحاجات اللي زيها ويسيب اسم المكان: BorgAlarab-poc2 -> BorgAlarab."""
    n = re.sub(r"[-_ ]*(?<![A-Za-z])poc[-_ ]?\d*", " ", n or "", flags=re.IGNORECASE)
    n = re.sub(r"[-_ ]+(?:mtx|ptn|atn|hu)\s*$", "", n.strip(), flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", n).strip(" -_")


def _norm_place(n):
    n = re.sub(r"[^a-z]", "", _clean_hub_name(n).lower())
    return n[2:] if n.startswith(("el", "al")) and len(n) > 5 else n


def _similarity(a, b):
    a, b = _norm_place(a), _norm_place(b)
    if not a or not b:
        return 0.0
    if min(len(a), len(b)) >= 4 and (a in b or b in a):
        return 0.95
    return difflib.SequenceMatcher(None, a, b).ratio()


HUB_MATCH_MIN = 0.75   # اقل تشابه بين اسم الهاب في الشيت واسم جهازه في الـ NCE


def _alias_hub_hint(line, site):
    """اسم المكان اللي في اسم الـ alarm بعد رقم السايت: FTTS_2241-SidiBishr_to_... => SidiBishr."""
    m = re.search(r"(?<![A-Za-z0-9])" + re.escape(site) + r"(?:[_\-]\d(?![A-Za-z0-9]))?-([A-Za-z][A-Za-z0-9\-]*)",
                  _alias_text(line) or "", re.IGNORECASE)
    return m.group(1) if m else ""


def _pick_hub_name(cands, hint=""):
    """اسم الهاب من الشيت لما ميتعرفش من الـ alarm: الاسم الاشبه بالمكتوب في اسم الـ alarm (hint)،
    ولو مفيش: اول اسم فيه POC بس من غير الـ POC، غير كده اول اسم. (بدون اي اضافات)"""
    if not cands:
        return ""
    if len(cands) > 1 and hint:
        best, score = max(((c, _similarity(c, hint)) for c in cands), key=lambda t: t[1])
        if score >= HUB_MATCH_MIN and _clean_hub_name(best):
            return _clean_hub_name(best)
    for c in [c for c in cands if re.search(r"poc", c, re.IGNORECASE)] + list(cands):
        cl = _clean_hub_name(c)
        if cl:
            return cl
    return ""


def _nm(s):
    """اسم متطبّع للمقارنة (حروف وارقام صغيرة بس، من غير POC)، ومن غير El/Al في الاول."""
    k = re.sub(r"[^a-z0-9]", "", _clean_hub_name(s).lower())
    return k[2:] if k.startswith(("el", "al")) and len(k) > 5 else k


def _match_alarm_name(cands, texts):
    """الهاب ليه اكتر من اسم في الشيت: بنقارنهم بالنصوص اللي جاية من الـ alarm (اسم جهاز الهاب في Alarm Source،
    الـ Alias، الصف نفسه) ونختار الاسم اللي موجود فيها (الاطول/الادق اولا). لو مفيش ولا واحد موجود بيرجع ''."""
    prepared = []
    for t in texts:
        t = str(t or "")
        if not t.strip():
            continue
        toks = [x for x in re.split(r"[^A-Za-z0-9]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", t)) if x]
        toks += [x for x in re.split(r"[^A-Za-z0-9]+", t) if x]           # الكلمات زي ما هي (قبل تقسيم الـ camelCase)
        toks = list(dict.fromkeys(toks))
        pairs = [toks[i] + toks[i + 1] for i in range(len(toks) - 1)]
        prepared.append((re.sub(r"[^a-z0-9]", "", t.lower()), [_nm(x) for x in toks + pairs if _nm(x)]))
    best, best_score = "", 0.0
    for c in cands:
        name = _clean_hub_name(c)
        ck = _nm(c)
        if not name or len(ck) < 3:
            continue
        score = 0.0
        for squashed, toks in prepared:
            if len(ck) >= 4 and ck in squashed:
                score = max(score, 2 + len(ck) / 100.0)                   # الاسم مكتوب فعلا جوه الـ alarm
            elif ck in toks:
                score = max(score, 2 + len(ck) / 100.0)
            else:
                sim = max((difflib.SequenceMatcher(None, ck, tk).ratio() for tk in toks if len(tk) >= 4), default=0.0)
                if sim >= HUB_MATCH_MIN:
                    score = max(score, sim)
        if score > best_score:
            best, best_score = name, score
    return best


def hub_label(code, hint="", context=""):
    """كود الهاب + اسمه. الاولوية: HUB_NAMES (يدوي).
    لو الهاب ليه اكتر من اسم في الشيت (HUB_NAMES_DB): بنقارنهم باسم جهاز الهاب في الـ alarm source وبالـ Alias (hint)
    وبالصف نفسه (context) ونختار الاسم الموجود في الـ alarm. لو مفيش مطابقة، او الهاب ليه اسم واحد:
    اسم الهاب من الـ alarm نفسه (hub_auto)، وبعدين الاشبه في الشيت."""
    name = HUB_NAMES.get(code)
    if not name:
        cands = HUB_NAMES_DB.get(code.upper(), [])
        if len(cands) > 1:
            name = _match_alarm_name(cands, [hub_auto.get(code, ""), *sorted(hub_dev.get(code, ())), hint, context])
        if not name:
            name = _clean_hub_name(hub_auto.get(code, "")) or _pick_hub_name(cands, hint)
    return f"{code} {name}" if name else code


def _clean_row(text):
    """بيشيل الاوقات وارقام الـ Index والـ Tunnel عشان ماتتفهمش على انها رقم سايت."""
    text = TS_RE.sub(" ", text)
    text = re.sub(r"If Index=\d+", " ", text)
    return re.sub(r"(?:Tunnel|Ethernet)[\d/]+", " ", text)


def _alias_key(alias):
    """مفتاح مقارنة لاسم الـ alarm: حروف وارقام صغيرة بس (بيتقطع عند اي خلية تانية)."""
    a = re.split(r"\t| \| ", alias or "")[0]
    return re.sub(r"[^a-z0-9]", "", a.lower())


site_mtx = {}                            # مثلا 1528 -> RMD POC13 (متعلم من صفوف الـ MTX لـ FTTS الرايح MTX)


def update_site_mtx(rows):
    """FTTS رايح MTX: صف الـ MTX (RMD-PTN_POC13_...) بيربط ارقام السايتات في الـ Alias بالـ MTX ده، فالـ Direction يطلع حتى لو الصف المحفوظ هو صف السايت."""
    for raw in rows:
        text = _clean_row(raw)
        alias = _alias_text(text)
        if "ftts" not in alias.lower():
            continue
        mtx = _mtx_from_source(text)
        if not mtx:
            continue
        for tok in re.split(r"[^A-Za-z0-9]+", alias):
            if _SITE_ID_RE.match(tok) and not tok.upper().startswith(("H", "POC")):
                site_mtx[tok.upper()] = mtx


def update_site_hub(rows):
    """
    كل صف جهازه هاب (H4155 / HJ9916 ...) بنقرا منه:
      - اسم الهاب (بعد M14 في اسم الجهاز)
      - ارقام السايتات (A6731 / 4197) اللي في الـ Alias، ونربطها بالهاب ده
    كده حتى لو الصف اللي واقع هو صف السايت بس، نعرف هابه من صف الهاب.
    """
    for raw in rows:
        text = _clean_row(raw)
        alias = _alias_text(text)
        for m in _DEV_RE.finditer(text):
            code = m.group(1)
            name = area_from_device(m.group(0))
            hub_dev.setdefault(code, set()).add(m.group(0))
            ak = _alias_key(alias)
            if len(ak) >= 8 and "ftts" in ak:
                alias_hub[ak] = code          # صف الهاب بيربط الـ Alias ده بالهاب (حتى لو الـ Alias مفيهوش رقم سايت)
            if name:
                hub_auto[code] = name
            for tok in re.split(r"[^A-Za-z0-9]+", alias):
                if _SITE_ID_RE.match(tok) and not tok.upper().startswith("H"):
                    site_hub[tok.upper()] = code
            for lr in re.findall(r"LR\d+", text, re.IGNORECASE):
                site_hub[lr.upper()] = code


_MTX_POC_RE = re.compile(r"(?<![A-Za-z0-9])([A-Z]{2,3}\d?)[_\- ]?(?i:POC)[ _]?(\d{1,3})(?![0-9])")
_MTX_ONLY_RE = re.compile(r"(?<![A-Za-z0-9])([A-Z]{2,3})(?![A-Za-z0-9])")


def _find_mtx(text, allow_bare=True):
    """MTX = 2 او 3 حروف كابيتال (BS / TNT / MKT)، ولو جنبه POC بنكتبه معاه: BS POC13."""
    for m in _MTX_POC_RE.finditer(text or ""):
        if m.group(1) not in _MTX_BLACKLIST:
            return f"{m.group(1)} POC{m.group(2)}"
    if allow_bare:
        for m in _MTX_ONLY_RE.finditer(text or ""):
            if m.group(1) not in _MTX_BLACKLIST:
                return m.group(1)
    return ""


def _mtx_from_source(text):
    """لو جهاز الـ alarm نفسه MTX (زي RMD-PTN_POC13_...) بنطلع منه الـ MTX: RMD POC13 (FTTS واصل بين سايت و MTX)."""
    try:
        kind, code = row_node(text or "")
    except Exception:
        return ""
    if kind == "mtx" and code and code not in _MTX_BLACKLIST:
        m = re.search(re.escape(code) + r"[-_ ]?PTN[_-]?POC(\d+)", text or "", re.I)
        return f"{code} POC{m.group(1)}" if m else code
    return ""


def _hub_code_for(label, line):
    """كود الهاب: من جهاز الصف نفسه لو هو هاب، وإلا من اللي اتعلمناه من صفوف الهاب، وإلا اي كود هاب في الصف."""
    text = line or ""
    m = _DEV_RE.search(text)
    if m:
        return m.group(1)
    key = label.split()[-1] if label.startswith("FTTS") else label
    if site_hub.get(key):
        return site_hub[key]
    ak = _alias_key(_alias_text(text))
    if ak and alias_hub.get(ak):
        return alias_hub[ak]
    m = _HUB_RE.search(text)
    return m.group(1) if m else ""


_PLACE_STOP = re.compile(r"^(to|poc\d*|pop\d*|bh|ring|tdm|te|lr\d+|\d+g|\d*ge[\d/]*|\d+)$", re.IGNORECASE)


def _alias_place(alias):
    """اسم المكان (الهاب) من اسم الـ alarm اللي جاي من ناحية الـ MTX: To-Dallah-1G-LR1954 => Dallah."""
    toks = [t for t in re.split(r"[_\-\s]+", alias or "") if t]
    keep = [t for t in toks if not _PLACE_STOP.match(t) and not re.fullmatch(r"[A-Z]{2,4}\d?", t)]
    return "-".join(keep[:3])


def hub_from_place(place):
    """كود الهاب من اسم المكان عن طريق شيت الهابات: لو فيه هاب واحد واضح بيشبهه (غير كده فاضي)."""
    if not place:
        return ""
    k = _place_key(place)
    exact = [c for c, names in HUB_NAMES_DB.items() if any(_place_key(n) == k for n in names)]
    if len(exact) == 1:
        return exact[0]                  # اسم مطابق بالظبط لهاب واحد بس = هو (قبل المقارنة التقريبية)
    best, second, code = 0.0, 0.0, ""
    for c, names in HUB_NAMES_DB.items():
        sc = max((_similarity(n, place) for n in names), default=0.0)
        if sc > best:
            best, second, code = sc, best, c
        elif sc > second:
            second = sc
    return code if best >= 0.85 and best - second >= 0.05 else ""


def report_ready(label, line):
    """الريبورت لازم يبقى فيه اتجاه: الهاب (او الـ MTX لو الـ FTTS اتجاهه MTX). الـ LR اللي اتسمع من ناحية الـ MTX بس
    بياخد اسم الهاب من اسم الـ alarm، فمبيفضلش من غير ريبورت."""
    text = line or ""
    if label.startswith("FTTS") and (_find_mtx(_alias_text(text), allow_bare=False) or _mtx_from_source(text)):
        return True
    if _hub_code_for(label, text):
        return True
    return label.startswith("LR") and bool(_direction("down", label, text))


def _direction(kind, label, line):
    """
    FTTS : SITE<>HUB-CODE HUB-NAME    مثال: J1375<>HJ9916 SHABRAMANT
           SITE<>MTX POC              لو ناحية MTX (مثال: 4197<>BS POC13)
    LR   : HUB-CODE HUB-NAME<>MTX POC (مثال: H1999 Sheraton<>MKT POC12)
    """
    text = line or ""
    alias = _alias_text(text)
    hub_code = _hub_code_for(label, text)

    if label.startswith("FTTS"):
        site = label.split()[-1]          # FTTS A6731 -> A6731
        mtx = _find_mtx(alias, allow_bare=False) or _mtx_from_source(text) or site_mtx.get(site.upper(), "")
        if mtx:
            return f"{site}<>{mtx}"
        hub = hub_label(hub_code, _alias_hub_hint(text, site), text) if hub_code else ftts_hub_fallback(site, text)
        return f"{site}<>{hub}" if hub else site

    hub = hub_label(hub_code, "", text) if hub_code else ""
    if not hub:                                   # اتسمع من ناحية الـ MTX بس: الهاب من اسم المكان في الـ alarm
        place = _alias_place(alias)
        code = hub_from_place(place)
        hub = hub_label(code, place, text) if code else place
    full = sorted((current_lr.get(label) or {}).get("mtx_full", ()))
    mtx = _mtx_from_source(text) or (full[0] if full else "") or _find_mtx(alias) or _find_mtx(text)   # اسم جهاز الـ MTX اولا (CA5 POC11)
    if hub and mtx:
        return f"{hub}<>{mtx}"
    return f"{hub}<>{mtx}".strip("<>") if (hub or mtx) else ""


def _ftts_link_index(line, site):
    """رقم اللينك من اسم الـ alarm: 2nd_FTTS_5730 / FTTS_5730_2 => '2'. None لو الاسم مفيهوش رقم."""
    o = alias_link_ord(line, site)
    return str(o) if o else None


_ftts_sheet_rates = {"map": None}


def _norm_rate(v):
    """قيمة عمود TE sent capacity -> 1G / 10G / 25G ... (رقم بالـ Mbps زي 10000 او نص زي 10G)."""
    t = str(v or "").strip().upper().replace(",", "")
    if not t or t in ("-", "--", "N/A", "NA", "NONE"):
        return ""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(G|GB|GBPS|GE|M|MB|MBPS)?", t)
    if not m:
        return ""
    x = float(m.group(1))
    unit = (m.group(2) or "").upper()
    if unit.startswith("M") or (not unit and x >= 100):      # Mbps
        x = x / 1000.0
    if x <= 0:
        return ""
    return f"{int(x)}G" if x == int(x) else f"{x:g}G"


def _load_ftts_sheet_rates():
    """site -> {رقم اللينك: rate} من شيت FTTS_Inservice*.xlsx: اسم الـ FTTS في عمود Link والـ rate تحت TE sent capacity."""
    import glob
    mp = {}
    files = sorted(glob.glob(os.path.join(_HERE, FTTS_SHEET_PATTERN)), key=os.path.getmtime)
    if files:
        try:
            for rows in read_xlsx_sheets(files[-1]):
                hi = next((i for i, r in enumerate(rows[:15])
                           if any(re.fullmatch(r"link", str(v).strip().lower()) for v in r.values())
                           and any("te sent capacity" in str(v).lower() for v in r.values())), None)
                if hi is None:
                    continue
                hdr = rows[hi]
                link_c = next(c for c, v in hdr.items() if re.fullmatch(r"link", str(v).strip().lower()))
                cap_c = next(c for c, v in hdr.items() if "te sent capacity" in str(v).lower())
                for r in rows[hi + 1:]:
                    name = str(r.get(link_c) or "").strip()
                    m = re.search(r"(?:FTTS[\s_-]*)?([A-Za-z]{0,2}\d{3,5}[A-Za-z]?)", name)
                    rate = _norm_rate(r.get(cap_c))
                    if not m or not rate:
                        continue
                    site = _norm_site(m.group(1))
                    o = alias_link_ord(name, site)
                    mp.setdefault(site, {}).setdefault(str(o) if o else "1", rate)
                break
            print(f"[rate] FTTS sheet: {len(mp)} sites with TE sent capacity ({os.path.basename(files[-1])})" if mp else
                  f"[rate] {os.path.basename(files[-1])}: no 'Link' + 'TE sent capacity' columns found - sheet rate disabled", flush=True)
        except Exception as ex:
            print(f"[rate] could not read {os.path.basename(files[-1])}: {ex}", flush=True)
    _ftts_sheet_rates["map"] = mp


def ftts_rate(label, line="", ords=None):
    """rate الـ FTTS: (1) من بيانات الـ alarm نفسها (1103) لو فيها، (2) من شيت FTTS in service (عمود Link / TE sent capacity)،
    (3) من الجدول الثابت اللي جوه الكود."""
    if not label.startswith("FTTS"):
        return ""
    site = label.split()[-1].upper()
    r = lr_rate(line) if line else ""                      # 1103: من الـ Alias / نوع البورت
    if r:
        return r
    if _ftts_sheet_rates["map"] is None:
        _load_ftts_sheet_rates()
    for links in (_ftts_sheet_rates["map"].get(_norm_site(site)), FTTS_LINK_RATES.get(site)):
        if not links:
            continue
        if ords:
            rs = [links.get(str(o)) for o in ords]
            if all(rs):
                return " / ".join(dict.fromkeys(rs))
        else:
            r = links.get(_ftts_link_index(line, site) or "")
            if r:
                return r
            if len(set(links.values())) == 1:
                return next(iter(links.values()))
    return FTTS_RATES.get(site, "")


_LR_RATE_ALIAS = re.compile(r"(?<![A-Za-z0-9])(\d{1,3})G(?![A-Za-z0-9])")
_LR_RATE_IFACE = re.compile(r"If\s+Name=(?:(\d{1,3})GE|(X)Gigabit|(Gigabit|GE))", re.I)


def lr_rate(line):
    """rate الـ LR: 1G / 10G / 25G ... من الـ Alias (جنب رقم الـ LR)، ولو مش مكتوب هناك من اسم الـ port (25GE.. = 25G)."""
    text = line or ""
    m = re.search(r"Alias=(\S+)", text)
    alias = m.group(1) if m else text
    m = _LR_RATE_ALIAS.search(alias)
    if m:
        return f"{int(m.group(1))}G"
    m = _LR_RATE_IFACE.search(text)
    if m:
        if m.group(1):
            return f"{int(m.group(1))}G"
        return "10G" if m.group(2) else "1G"
    return ""


def up_from_down(text, up_time=None):
    """تمب الـ Up من تمب الـ Down (بتعديلاتك): بس العنوان بيبقى UP وخانة UP Time هي اللي بتتغير."""
    out, title_done, up_done = [], False, False
    for ln in text.split("\n"):
        if ln.strip().startswith("```"):
            out.append(ln)
            continue
        if not title_done and ln.strip():
            title_done = True
            if ln.rstrip().endswith(" Down"):
                ln = ln.rstrip()[:-5] + " UP"
        elif ln.strip().lower().startswith("up time"):
            ln = f"UP Time: {_report_time(up_time)}"
            up_done = True
        out.append(ln)
    if not up_done:
        idx = len(out)
        for k in range(len(out) - 1, -1, -1):
            if out[k].strip().startswith("```"):
                idx = k
                break
        out.insert(idx, f"UP Time: {_report_time(up_time)}")
    return "\n".join(out)


def ftts_fields(label, sides, line="", ords=None):
    """FTTS بس: السايت ظاهر (مع الهاب او من غيره) = SA No / Node isolation No / TKT Mail / RC UI.
    الهاب (او الـ MTX) بس ظاهر = SA Yes / Node isolation Yes / TKT Mail / RC Power. غير كده بيسيبهم فاضيين."""
    f = {"rate": ftts_rate(label, line, ords), "sa": "", "iso": "", "tkt": "", "rc": ""}
    if label.startswith("LR"):                      # LR: rate من الـ Alias/الـ port، و SA No / Node isolation No / RC UI
        f.update(rate=lr_rate(line), sa="No", iso="No", rc="UI")
        return f
    if not label.startswith("FTTS"):
        return f
    sd = set(sides or ())
    if "site" in sd:                                  # السايت ظاهر (معاه الهاب او من غيره) = مش باور
        f.update(sa="No", iso="No", tkt="Mail", rc="UI")
    elif "hub" in sd:
        f.update(sa="Yes", iso="Yes", tkt="Mail", rc="Power")
    return f


def _kv(name, val):
    return f"{name} {val}" if val else name


def build_report(kind, label, since, up_time=None, line="", sides=None, ords=None, util=""):
    """الشكل: Down ... Down Time / Up ... Up Time. الـ FTTS بيتملا منه rate / SA / Node isolation / TKT / RC، واللي باقي بيفضل فاضي."""
    ot = ords_text(ords) if label.startswith("FTTS") else ""
    title = f"{_report_name(label)}{f' ({ot})' if ot else ''} {'Down' if kind == 'down' else 'UP'}"
    fl = ftts_fields(label, sides, line, ords)
    lines = [
        title,
        f"Direction: {_direction(kind, label, line)}",
        _kv("LR & rate:", fl["rate"]),
        _kv("SA:", fl["sa"]),
        _kv("Node isolation:", fl["iso"]),
        _kv("Utilization:", util),
        _kv("TKT :", fl["tkt"]),
        _kv("RC :", fl["rc"]),
        f"Down Time: {_report_time(since)}",
        f"UP Time: {_report_time(up_time)}",
    ]
    return "```\n" + "\n".join(lines) + "\n```"


def slack_worker():
    while True:
        text = slack_q.get()
        if not SLACK_ENABLED or not SLACK_WEBHOOK_URL:
            log("[Slack not sent - SLACK_WEBHOOK_URL is empty or SLACK_ENABLED is False]\n" + text)
            continue
        try:
            req = urllib.request.Request(SLACK_WEBHOOK_URL, data=json.dumps({"text": text}).encode("utf-8"),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=15) as r:
                r.read()
            log("[Slack sent]")
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "replace")[:200]
            except Exception:
                pass
            log(f"[Slack send failed] HTTP {e.code} {e.reason} {body}")
        except urllib.error.URLError as e:
            log(f"[Slack send failed] network error: {e.reason}  (check proxy / firewall / URL)")
        except Exception as e:
            log(f"[Slack send failed] {type(e).__name__}: {e}")


def fmt_dur(sec):
    sec = max(0, int(sec))
    if sec < 60:
        return f"{sec}s"
    m = sec // 60
    if m < 60:
        return f"{m} min"
    return f"{m // 60}h {m % 60:02d}m"


# ======================= الواجهة (بوكس جانبي + رسالة التنبيه) =======================
UI_INSTANCE = None


# ======================= قايمة بسكرول ناعم (عجلة الماوس) =======================
_scroll_lists = []


class ScrollList:
    """Canvas + Frame جوّاه؛ لو المحتوى اطول من max_h بيظهر سكرول بار رفيع بحواف مدورة وبيتحرك بنعومة."""
    BAR_W = 8
    STEP = 70          # بكسل لكل نقرة عجلة

    def __init__(self, tk, parent, width, bg, max_h, thumb="#3A4150", thumb_hot="#7A869A"):
        self.tk, self.width, self.bg, self.max_h = tk, width, bg, max_h
        self.thumb, self.thumb_hot = thumb, thumb_hot
        self.frame = tk.Frame(parent, bg=bg)
        self.cv = tk.Canvas(self.frame, width=width, height=1, bg=bg, highlightthickness=0, bd=0)
        self.cv.pack()
        self.inner = tk.Frame(self.cv, bg=bg)
        self.cv.create_window(0, 0, window=self.inner, anchor="nw", width=width)
        self.bar = tk.Canvas(self.frame, width=self.BAR_W, height=1, bg=bg, highlightthickness=0, bd=0)
        self.content_h = self.view_h = 1
        self.offset = self.target = 0.0
        self._anim = self._cool = None
        self._flash_on = self._hover = False
        self._drag = None
        self.bar.bind("<Enter>", lambda e: self._set_hover(True))
        self.bar.bind("<Leave>", lambda e: self._set_hover(False))
        self.bar.bind("<ButtonPress-1>", self._bar_press)
        self.bar.bind("<B1-Motion>", self._bar_move)
        self.bar.bind("<ButtonRelease-1>", self._bar_release)
        self.frame.bind("<Destroy>", self._on_destroy)
        _scroll_lists.append(self)

    def _on_destroy(self, e):
        if e.widget is self.frame and self in _scroll_lists:
            _scroll_lists.remove(self)

    def _limit(self):
        return max(0, self.content_h - self.view_h)

    def update(self):
        """بيتنادى بعد ما الصفوف تتبني: بيظبط الارتفاع الظاهر وبيظهر/يخفي السكرول بار."""
        self.inner.update_idletasks()
        self.content_h = max(1, self.inner.winfo_reqheight())
        cap = self.max_h() if callable(self.max_h) else self.max_h
        self.view_h = max(1, min(self.content_h, int(cap)))
        self.cv.config(height=self.view_h, scrollregion=(0, 0, self.width, self.content_h))
        self.offset = self.target = min(max(self.offset, 0.0), float(self._limit()))
        self.cv.yview_moveto(self.offset / self.content_h)
        if self._limit() > 0:
            self.bar.place(relx=1.0, x=0, y=0, anchor="ne", relheight=1.0, width=self.BAR_W)
        else:
            self.bar.place_forget()
        self.draw()

    def _geom(self):
        pad = 4
        track = max(1, self.view_h - 2 * pad)
        th = max(30.0, track * self.view_h / self.content_h)
        th = min(th, track)
        lim = self._limit()
        ty = pad + (track - th) * (self.offset / lim if lim else 0)
        return pad, track, th, ty, lim

    def draw(self):
        try:
            self.bar.delete("all")
            pad, track, th, ty, lim = self._geom()
            if lim <= 0:
                return
            hot = self._hover or self._flash_on or self._drag is not None
            round_rect(self.bar, 2, ty, self.BAR_W - 2, ty + th, 2,
                       fill=self.thumb_hot if hot else self.thumb, outline="")
        except self.tk.TclError:
            pass

    def _set_hover(self, v):
        self._hover = v
        self.draw()

    def _flash(self):
        self._flash_on = True
        if self._cool is not None:
            try:
                self.cv.after_cancel(self._cool)
            except Exception:
                pass

        def off():
            self._cool = None
            self._flash_on = False
            self.draw()
        self._cool = self.cv.after(700, off)

    def scroll_by(self, px):
        if self._limit() <= 0:
            return False
        self.target = min(max(self.target + px, 0.0), float(self._limit()))
        self._flash()
        if self._anim is None:
            self._step()
        return True

    def _step(self):
        try:
            d = self.target - self.offset
            if abs(d) < 0.6:
                self.offset = self.target
                self._anim = None
            else:
                self.offset += d * 0.3
                self._anim = self.cv.after(16, self._step)
            self.cv.yview_moveto(self.offset / self.content_h)
            self.draw()
        except self.tk.TclError:
            self._anim = None

    def _stop_anim(self):
        if self._anim is not None:
            try:
                self.cv.after_cancel(self._anim)
            except Exception:
                pass
            self._anim = None

    def _bar_press(self, e):
        pad, track, th, ty, lim = self._geom()
        if lim <= 0:
            return
        self._stop_anim()
        self._drag = (e.y - ty) if ty <= e.y <= ty + th else th / 2
        self._bar_move(e)

    def _bar_move(self, e):
        if self._drag is None:
            return
        pad, track, th, ty, lim = self._geom()
        if lim <= 0:
            return
        ratio = (e.y - self._drag - pad) / max(1.0, track - th)
        self.offset = self.target = min(max(ratio, 0.0), 1.0) * lim
        self.cv.yview_moveto(self.offset / self.content_h)
        self.draw()

    def _bar_release(self, e):
        self._drag = None
        self.draw()


def handle_wheel(widget, delta):
    """بيدور على القايمة اللي المؤشر فوقها (حتى لو الفوكس في مكان تاني) ويسكرولها."""
    w = widget
    while w is not None:
        for sl in list(_scroll_lists):
            if w is sl.frame:
                return sl.scroll_by(-delta / 120.0 * ScrollList.STEP)
        w = getattr(w, "master", None)
    return False


class PillSwitch:
    """سويتش زي بتاع التليفون. get() -> bool، set_(bool)، النصوص تتغير مع الحالة. الأبعاد من SWITCH_* فوق."""

    def __init__(self, root, parent, bg, get, set_, txt_on, txt_off, on_color, on_fg, width=7, pad=(6, 16)):
        import tkinter as tk
        self.root, self.get, self.set_, self.txt_on, self.txt_off = root, get, set_, txt_on, txt_off
        self.on_color, self.on_fg = on_color, on_fg
        self.box = tk.Frame(parent, bg=bg)
        self.box.pack(side="right", padx=pad)
        self.txt = tk.Label(self.box, text="", width=width, anchor="e", bg=bg, font=("Segoe UI", 8, "bold"), cursor="hand2")
        self.txt.pack(side="left", padx=(0, 5))
        self.cv = tk.Canvas(self.box, width=SWITCH_W + 2, height=SWITCH_H + 2, bg=bg, highlightthickness=0, cursor="hand2")
        self.cv.pack(side="left")
        for w in (self.cv, self.txt):
            w.bind("<Button-1>", lambda ev: self.toggle())
        self.paint()

    def draw(self, t):
        """t = 0 (off) .. 1 (on). بيرسم المستطيل (track) والدايرة (knob)."""
        W, H, K = SWITCH_W, SWITCH_H, SWITCH_KNOB
        on = t > 0.5
        col = self.on_color if on else SWITCH_OFF
        cv = self.cv
        cv.delete("all")
        cv.create_oval(1, 1, H + 1, H + 1, fill=col, outline=col)
        cv.create_oval(W - H + 1, 1, W + 1, H + 1, fill=col, outline=col)
        cv.create_rectangle(1 + H // 2, 1, W + 1 - H // 2, H + 1, fill=col, outline=col)
        pad = (H - K) // 2 + 1
        x = pad + (W - K - 2 * (pad - 1)) * t
        cv.create_oval(x, pad, x + K, pad + K, fill="#FFFFFF" if on else SWITCH_KNOB_OFF, outline="")

    def _label(self):
        a = self.get()
        self.txt.config(text=self.txt_on if a else self.txt_off, fg=self.on_fg if a else "#8A96AB")

    def paint(self):
        self.t = 1.0 if self.get() else 0.0
        self.draw(self.t)
        self._label()

    def _anim(self):
        target = 1.0 if self.get() else 0.0
        self.t = min(1.0, max(0.0, self.t + (0.34 if target > self.t else -0.34)))
        self.draw(self.t)
        if self.t != target:
            self.root.after(16, self._anim)

    def toggle(self):
        self.set_(not self.get())
        self._label()
        self._anim()


class UI:
    BG, CARD, HEAD = "#07080F", "#0D1120", "#0A0D18"
    BORDER = "#00BCD4"
    RED, RED_L, RED_D = "#FF1744", "#FF5C7C", "#7A0A24"
    ORANGE, ORANGE_L = "#FF9100", "#FFC107"          # برتقاني غامق
    GREEN, GREEN_L, GREEN_D = "#39FF14", "#7CFF6B", "#00A82D"

    ALPHA = 0.97
    KEY = "#010203"      # لون بيتحول لشفاف (عشان العلامة تبقى دايرة حقيقية)

    def __init__(self):
        import tkinter as tk
        self.tk = tk
        self.root = tk.Tk()
        self._imgs = {}
        self.alerts = queue.Queue()
        self.flap_alerts = queue.Queue()
        self.page_alerts = queue.Queue()
        self.rtip = None
        self.editors = {}
        self.popup = None
        self.confirm = None
        self.sig = None
        self.tip = None          # النافذة اللي بتظهر لما تحط الماوس على صف مجمّع
        self.pos = None
        self.cur_size = (WIDGET_WIDTH, 100)
        self.collapsed = False
        self.animating = False
        self._moved = False
        self._press = (0, 0)
        self.sub_items = {}
        self.dots = []
        self.blink = False
        self._dx = self._dy = 0

        r = self.root
        r.title("NCE Watch")
        r.overrideredirect(True)
        r.attributes("-topmost", True)
        try:
            r.attributes("-alpha", self.ALPHA)
        except Exception:
            pass
        r.configure(bg=self.BORDER)

        box = tk.Frame(r, bg=self.BG)
        box.pack(fill="both", expand=True, padx=1, pady=1)
        self.box = box

        # الدايرة الصغيرة (بتظهر بدل البوكس لما تدوس –)
        self.bubble = tk.Canvas(r, width=BUBBLE_SIZE, height=BUBBLE_SIZE, bg=self.KEY,
                                highlightthickness=0, bd=0, cursor="hand2")
        self.bubble.bind("<ButtonPress-1>", self.bubble_press)
        self.bubble.bind("<B1-Motion>", self.bubble_motion)
        self.bubble.bind("<ButtonRelease-1>", self.bubble_release)

        self.header = tk.Frame(box, bg=self.HEAD)
        self.header.pack(fill="x")
        self.title = tk.Label(self.header, text="NCE WATCH", bg=self.HEAD, fg="#CFD8DC",
                              font=("Segoe UI", 9, "bold"))
        self.title.pack(side="left", padx=(12, 6), pady=8)
        self.btn_close = self.icon_button(self.header, "x", self.confirm_close, "#FF1744")
        self.btn_close.pack(side="right", padx=(2, 10), pady=6)
        self.btn_min = self.icon_button(self.header, "min", self.collapse, "#1B2440")
        self.btn_min.pack(side="right", padx=2, pady=6)
        self.btn_bell = self.bell_button(self.header)
        self.btn_bell.pack(side="right", padx=2, pady=6)
        # عدادات: اخضر / برتقاني / احمر (من اليمين لليسار)
        self.cnt_green = tk.Label(self.header, text="", bg=self.HEAD, fg=self.GREEN_L, font=("Segoe UI", 9, "bold"))
        self.cnt_green.pack(side="right", padx=3)
        self.cnt_orange = tk.Label(self.header, text="", bg=self.HEAD, fg=self.ORANGE_L, font=("Segoe UI", 9, "bold"))
        self.cnt_orange.pack(side="right", padx=3)
        self.cnt_red = tk.Label(self.header, text="", bg=self.HEAD, fg=self.RED_L, font=("Segoe UI", 9, "bold"))
        self.cnt_red.pack(side="right", padx=3)
        def _set_auto(v):
            AUTO_SEND["v"] = v
            note("[mode] AUTOMATIC: reports are sent to Slack by themselves" if v else "[mode] MANUAL: press Send to post a report")

        def _set_ssh(v):
            if v and not ssh_enable_request(self.root):          # اتعمل Skip في الأول: بيطلب اليوزر والباسورد دلوقتي
                SSH_ENABLED["v"] = False
                note("[ssh] stays OFF: no TACACS account entered")
                return
            SSH_ENABLED["v"] = v
            if not v:
                util_boot["wait"] = False
            if v:
                util_boot["backfill"] = True      # دوّر على التمبات اللي من غير Utilization وهات لها
            note("[ssh] ON: utilization via SSH (checking templates without utilization)" if v else "[ssh] OFF: no new SSH; a running session is closed first")

        self.sw_auto = PillSwitch(self.root, self.header, self.HEAD, lambda: AUTO_SEND["v"], _set_auto, "AUTO", "MANUAL", SWITCH_ON, self.GREEN_L)
        self.sw_ssh = PillSwitch(self.root, self.header, self.HEAD, lambda: SSH_ENABLED["v"], _set_ssh, "SSH ON", "SSH OFF", "#0097B2", "#5CE1F5", pad=(6, 6))
        self.root.after(3000, self._auto_loop)

        for w in (self.header, self.title):   # السحب من الهيدر
            w.bind("<ButtonPress-1>", self.drag_start)
            w.bind("<B1-Motion>", self.drag_move)

        # القايمة: بتنزل بالسكرول (عجلة الماوس) لو الصفوف كتير
        self.tab = "active"                  # active | muted
        self.tabbar = tk.Frame(box, bg=self.BG)
        self.tab_btns = {}
        for key, txt in (("active", "Active"), ("muted", "Deactivated"), ("flaps", "Flaps")):
            lb = tk.Label(self.tabbar, text=txt, bg=self.BG, fg="#4C5A70", font=("Segoe UI", 9, "bold"),
                          padx=12, pady=5, cursor="hand2")
            lb.pack(side="left", padx=(8 if key == "active" else 2, 0), pady=(6, 0))
            lb.bind("<Button-1>", lambda ev, k=key: self._set_tab(k))
            self.tab_btns[key] = lb
        self.tabbar_shown = False
        self.scroll = ScrollList(tk, box, WIDGET_WIDTH - 2, self.BG, self._list_max_h)
        self.scroll.frame.pack(fill="both", expand=True)
        self.body = self.scroll.inner
        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            r.bind_all(seq, self.on_wheel)

        self.refresh()
        round_window(self.root)
        self.root.after(1000, self.tick)

    def _auto_loop(self):
        try:
            auto_send_tick()
        except Exception as ex:
            log("auto send error:", ex)
        self.root.after(3000, self._auto_loop)

    def _list_max_h(self):
        sh = self.root.winfo_screenheight()
        return max(120, min(LIST_MAX_HEIGHT, sh - BOTTOM_MARGIN - 140))

    def on_wheel(self, e):
        try:
            w = self.root.winfo_containing(e.x_root, e.y_root)
        except Exception:
            return
        d = getattr(e, "delta", 0)
        if getattr(e, "num", None) == 4:
            d = 120
        elif getattr(e, "num", None) == 5:
            d = -120
        handle_wheel(w, d)

    def _img(self, key, size, layers, background=_KEY_RGB):
        """بيرسم الصورة مرة واحدة ويحفظها (مهم عشان Tk مايعملهاش garbage collect)."""
        if key not in self._imgs:
            data = base64.b64encode(png_bytes(size, render_icon(size, layers, background))).decode("ascii")
            self._imgs[key] = self.tk.PhotoImage(data=data)
        return self._imgs[key]

    def bell_button(self, parent):
        """زرار الجرس: مضاء = الزمارة والرسالة شغالين، مشطوب = موقوفين."""
        tk = self.tk
        S = 26
        cv = tk.Canvas(parent, width=S, height=S, bg=self.HEAD, highlightthickness=0, bd=0, cursor="hand2")
        self.bell_cv = cv
        self.bell_item = cv.create_image(S / 2, S / 2, image=None)
        cv.bind("<Button-1>", lambda e: self.root.after(1, self.toggle_alerts))
        cv.bind("<Enter>", lambda e: self.refresh_bell(hover=True))
        cv.bind("<Leave>", lambda e: self.refresh_bell(hover=False))
        self.refresh_bell(hover=False)
        return cv

    def refresh_bell(self, hover=False):
        S = 26

        def bell_in(x, y):
            if (x - 13) ** 2 + (y - 11) ** 2 <= 5.6 ** 2 and y <= 11.5:
                return True
            if 11 <= y <= 19 and abs(x - 13) <= 5.4 + (y - 11) * 0.42:
                return True
            if 19 <= y <= 20.4 and abs(x - 13) <= 8.2:
                return True
            return (x - 13) ** 2 + (y - 22.4) ** 2 <= 2.1 ** 2

        base = "#1B2440" if hover else "#131A2E"
        on = ALERTS_ON
        fg = _hex_rgb("#CFD8DC") if on else _hex_rgb("#90A4AE")
        layers = [(circle_in(S / 2, S / 2, S / 2 - 1), _hex_rgb(base)), (bell_in, fg)]
        if not on:
            layers.append((seg_in(8, 8, 18, 18, 2.2), _hex_rgb("#FF4569")))
        img = self._img(("bell", on, hover), S, layers, _hex_rgb(self.HEAD))
        self.bell_cv.itemconfig(self.bell_item, image=img)

    def toggle_alerts(self):
        global ALERTS_ON
        ALERTS_ON = not ALERTS_ON
        note("[bell] alerts", "ON" if ALERTS_ON else "OFF (muted)")
        if not ALERTS_ON and self.popup is not None:
            stop_sound()
        self.refresh_bell(hover=False)

    def icon_button(self, parent, kind, command, hover):
        """زرار دايري صغير بأيقونة ناعمة (– او x)، بيتغير لونه لما تعدي عليه."""
        tk = self.tk
        S = 26
        base = "#131A2E"
        glyph = _hex_rgb("#CFD8DC")
        if kind == "min":
            fs = seg_in(8, 13, 18, 13, 2.2)
        else:
            fs = any_of(seg_in(9, 9, 17, 17, 2.2), seg_in(17, 9, 9, 17, 2.2))

        def layers(col):
            return [(circle_in(S / 2, S / 2, S / 2 - 1), _hex_rgb(col)), (fs, glyph)]

        bg = _hex_rgb(self.HEAD)
        img_n = self._img(("icon", kind, base), S, layers(base), bg)
        img_h = self._img(("icon", kind, hover), S, layers(hover), bg)
        cv = tk.Canvas(parent, width=S, height=S, bg=self.HEAD, highlightthickness=0, bd=0, cursor="hand2")
        item = cv.create_image(S / 2, S / 2, image=img_n)
        cv.bind("<Enter>", lambda e: cv.itemconfig(item, image=img_h))
        cv.bind("<Leave>", lambda e: cv.itemconfig(item, image=img_n))
        cv.bind("<Button-1>", lambda e: self.root.after(1, command))
        return cv

    # ---------- السحب ----------
    def drag_start(self, e):
        self._dx = e.x_root - self.pos[0]
        self._dy = e.y_root - self.pos[1]

    def drag_move(self, e):
        self.pos = (e.x_root - self._dx, e.y_root - self._dy)
        self.root.geometry(f"+{self.pos[0]}+{self.pos[1]}")

    # ---------- الحركة الانسيابية ----------
    def animate(self, r0, r1, a0, a1, steps, done, ease="inout"):
        """بيحرّك المكان والحجم والشفافية من r0 لـ r1. ease: inout (ناعمة من الطرفين) او out (بتهدى في الآخر)."""
        self.animating = True

        def step(i):
            t = i / steps
            if ease == "out":
                k = 1 - (1 - t) ** 3
            else:
                k = t * t * (3 - 2 * t)
            x, y, w, h = (r0[j] + (r1[j] - r0[j]) * k for j in range(4))
            try:
                if r0 != r1:
                    self.root.geometry(f"{max(1, int(w))}x{max(1, int(h))}+{int(x)}+{int(y)}")
                self.root.attributes("-alpha", max(0.0, min(1.0, a0 + (a1 - a0) * k)))
            except Exception:
                pass
            if i < steps:
                self.root.after(ANIM_MS, lambda: step(i + 1))
            else:
                done()

        step(0)

    def collapse(self):
        """(–) البوكس يتلاشى بنعومة، وبعدين العلامة الصغيرة تظهر في نفس المكان (الركن العلوي اليمين)."""
        if self.collapsed or self.animating:
            return
        x, y = self.pos
        w, h = self.cur_size
        B = BUBBLE_SIZE
        bx = x + WIDGET_WIDTH - B

        def finish():
            self.animating = False
            self.refresh()

        def swap():
            self.box.pack_forget()
            self.bubble.pack()
            self.collapsed = True
            self.pos = (bx, y)
            self.cur_size = (B, B)
            self.root.configure(bg=self.BG)
            self.bubble.configure(bg=self.BG)
            _, n_red, n_or, n_gr = self.counts()
            self.draw_bubble(n_red, n_or, n_gr)
            self.root.geometry(f"{B}x{B}+{bx}+{y}")
            round_window(self.root)
            self.animate((bx, y, B, B), (bx, y, B, B), 0.0, self.ALPHA, 8, finish, ease="out")

        self.animate((x, y, w, h), (x, y, w, h), self.ALPHA, 0.0, 8, swap, ease="inout")

    def expand(self):
        """دوس على العلامة: تتلاشى، وبعدين البوكس يظهر بنعومة في نفس المكان."""
        if not self.collapsed or self.animating:
            return
        x, y = self.pos
        B = BUBBLE_SIZE
        nx = max(0, x + B - WIDGET_WIDTH)

        def finish():
            self.animating = False
            self.refresh()

        def swap():
            self.root.configure(bg=self.BORDER)
            self.collapsed = False
            self.bubble.pack_forget()
            self.box.pack(fill="both", expand=True, padx=1, pady=1)
            items, _, _, _ = self.counts()
            self.sig = None
            self.build_rows(items)
            self.root.update_idletasks()
            h = self.root.winfo_reqheight()
            sh = self.root.winfo_screenheight()
            ty = max(0, min(y, sh - h - BOTTOM_MARGIN))
            self.pos = (nx, ty)
            self.cur_size = (WIDGET_WIDTH, h)
            self.root.geometry(f"{WIDGET_WIDTH}x{h}+{nx}+{ty}")
            self.animate((nx, ty, WIDGET_WIDTH, h), (nx, ty, WIDGET_WIDTH, h), 0.0, self.ALPHA, 8, finish,
                         ease="out")

        self.animate((x, y, B, B), (x, y, B, B), self.ALPHA, 0.0, 8, swap, ease="inout")

    def bubble_press(self, e):
        if self.animating:
            return
        self._dx = e.x_root - self.pos[0]
        self._dy = e.y_root - self.pos[1]
        self._press = (e.x_root, e.y_root)
        self._moved = False

    def bubble_motion(self, e):
        if self.animating:
            return
        if abs(e.x_root - self._press[0]) + abs(e.y_root - self._press[1]) > 4:
            self._moved = True
        if self._moved:
            self.pos = (e.x_root - self._dx, e.y_root - self._dy)
            self.root.geometry(f"+{self.pos[0]}+{self.pos[1]}")

    def bubble_release(self, e):
        if not self._moved:      # كليك عادي (مش سحب) = افتح
            self.expand()

    def draw_bubble(self, n_red, n_or, n_gr):
        """العلامة الصغيرة: مربع غامق بحواف مستقيمة وإطار سمكه 3 بيتغير لونه حسب الحالة (احمر + اخضر مع بعض = بيبدل بينهم)، والرقم أو علامة الصح في النص."""
        B = BUBBLE_SIZE
        if n_red and n_gr:
            # في واحد وقع وواحد قام: الاطار بيبدل بين الاحمر والاخضر (ومعاه عدد كل واحد)
            if self.blink:
                color, num = self.RED, str(n_red)
            else:
                color, num = self.GREEN, str(n_gr)
        elif n_red:
            color, num = (self.RED if self.blink else self.RED_D), str(n_red)
        elif n_or:
            color, num = self.ORANGE, str(n_or)
        elif n_gr:
            color, num = self.GREEN, str(n_gr)
        else:
            color, num = self.GREEN, None
        # الاطار بلون الحالة ممتد لحد حافة النافذة (ويندوز بيدوّر الحافة بنفسه)، والجزء الداخلي الغامق حوافه مدورة
        layers = [
            (rrect_in(0, 0, B, B, 0), _hex_rgb(color)),
            (rrect_in(3, 3, B - 3, B - 3, 5), _hex_rgb(self.BG)),
        ]
        if num is None:
            layers.append((check_in(B / 2, B / 2, s=1.25, w=3.0), _hex_rgb(self.GREEN_L)))
        img = self._img(("sq3", color, num is None), B, layers, _hex_rgb(color))
        cv = self.bubble
        cv.delete("all")
        cv.create_image(B / 2, B / 2, image=img)
        if num is not None:
            cv.create_text(B / 2, B / 2 + 1, text=num, fill="white", font=("Segoe UI", 16, "bold"))

    # ---------- قفل البرنامج ----------
    def confirm_close(self):
        if self.confirm is not None or self.animating:
            return
        tk = self.tk
        top = tk.Toplevel(self.root)
        self.confirm = top
        top.overrideredirect(True)
        top.attributes("-topmost", True)
        top.configure(bg=self.BORDER)
        inner = tk.Frame(top, bg=self.BG)
        inner.pack(fill="both", expand=True, padx=1, pady=1)
        tk.Label(inner, text="Close NCE Watch?", bg=self.BG, fg="white",
                 font=("Segoe UI", 14, "bold")).pack(padx=24, pady=(20, 4), anchor="w")
        tk.Label(inner, text="Monitoring and alerts will stop.", bg=self.BG, fg="#9E9E9E",
                 font=("Segoe UI", 10)).pack(padx=24, anchor="w")
        row = tk.Frame(inner, bg=self.BG)
        row.pack(padx=18, pady=18)

        def cancel(_=None):
            self.confirm = None
            try:
                top.destroy()
            except Exception:
                pass

        def do_close(_=None):
            stop_sound()
            note("Closed by user.")
            try:
                self.root.destroy()
            except Exception:
                pass

        def pill(text, fill, hover, cmd):
            cv = tk.Canvas(row, width=120, height=40, bg=self.BG, highlightthickness=0, bd=0, cursor="hand2")
            rect = round_rect(cv, 0, 0, 120, 40, 16, fill=fill, outline="")
            cv.create_text(60, 20, text=text, fill="white", font=("Segoe UI", 11, "bold"))
            cv.bind("<Enter>", lambda e: cv.itemconfig(rect, fill=hover))
            cv.bind("<Leave>", lambda e: cv.itemconfig(rect, fill=fill))
            cv.bind("<Button-1>", lambda e: self.root.after(1, cmd))
            return cv

        pill("Cancel", "#161D33", "#1B2440", cancel).pack(side="left", padx=6)
        pill("Close", "#FF1744", "#FF4569", do_close).pack(side="left", padx=6)
        top.bind("<Escape>", cancel)
        top.update_idletasks()
        w, h = 320, top.winfo_reqheight()
        x = (top.winfo_screenwidth() - w) // 2
        y = max(20, (top.winfo_screenheight() - h) // 3)
        top.geometry(f"{w}x{h}+{x}+{y}")
        round_window(top)
        top.lift()
        top.focus_force()

    # ---------- رسم البوكس ----------
    def _set_tab(self, key):
        self.tab = key
        self.sig = None
        self.refresh()

    def _update_tabbar(self, n_muted):
        """التابات بتظهر بس لما يكون فيه متعطلين."""
        want = n_muted > 0 or bool(flap_history)
        if want and not self.tabbar_shown:
            self.tabbar.pack(fill="x", before=self.scroll.frame)
            self.tabbar_shown = True
        elif not want and self.tabbar_shown:
            self.tabbar.pack_forget()
            self.tabbar_shown = False
        self.tab_btns["muted"].config(text=f"Deactivated ({n_muted})")
        self.tab_btns["flaps"].config(text=f"Flaps ({len(flap_history)})")
        for k, lb in self.tab_btns.items():
            on = k == self.tab
            lb.config(bg="#0E1A2B" if on else self.BG, fg="#00E5FF" if on else "#4C5A70")

    def counts(self):
        items = visible_items()
        n_red = sum(1 for _, e in items if e["state"] == "red")
        n_or = sum(1 for _, e in items if e["state"] == "orange")
        n_gr = sum(1 for _, e in items if e["state"] == "green")
        self.cnt_red.config(text=f"\u25cf {n_red}")
        self.cnt_orange.config(text=f"\u25cf {n_or}")
        self.cnt_green.config(text=f"\u25cf {n_gr}")
        return items, n_red, n_or, n_gr

    def refresh(self):
        items, n_red, n_or, n_gr = self.counts()
        self.blink = not self.blink
        if self.animating:
            return
        if self.collapsed:
            self.draw_bubble(n_red, n_or, n_gr)
            return
        m_items = muted_items()
        if self.tab == "muted" and not m_items:
            self.tab = "active"
        if self.tab == "flaps" and not flap_history:
            self.tab = "active"
        view = m_items if self.tab == "muted" else items
        self._update_tabbar(len(m_items))
        if self.tab == "flaps":                      # history الفلابنج: صفوف لوحدها
            fsig = ("flaps", len(flap_history), flap_history[0]["at"] if flap_history else None)
            if fsig != self.sig:
                self.sig = fsig
                self.build_flap_rows()
                self.apply_geometry()
            return
        sig = (self.tab, len(m_items) > 0,
               tuple((l, e["state"], self._report_state(l, "up" if e["state"] == "green" else "down")) for l, e in view))
        if sig != self.sig:
            self.sig = sig
            self.build_rows(view)
            self.apply_geometry()

        now = datetime.now()
        for label, e in view:
            ref = self.sub_items.get(label)
            if ref is None:
                continue
            cv, iid = ref
            if e["state"] == "red":
                m = e.get("members")
                pre = f"{sum(1 for x in m if x[1] in ('red', 'orange'))} LRs  \u2022  " if m else ""
                cv.itemconfig(iid, text=f"{pre}Down {fmt_dur((now - e['since']).total_seconds())}  \u2022  since {fmt_clock(e['since'])}")
            elif e["state"] == "orange":
                left = max(0, RECOVER_CONFIRM_MINUTES * 60 - (now - e["absent_since"]).total_seconds())
                c = lr_chk.get(label)
                if left <= 0 and c and c["state"] != "ok":
                    cv.itemconfig(iid, text="Cleared \u2022 " + (c["note"] if c["state"] == "fail" else "checking tunnel / BFD..."))
                else:
                    cv.itemconfig(iid, text=f"Cleared \u2022 confirming {int(left) // 60}:{int(left) % 60:02d}")
        for cv, iid in self.dots:
            cv.itemconfig(iid, fill=self.RED if self.blink else self.RED_D)
        if self.tip:                                 # النافذة مفتوحة: بنحدّثها بالحالة الحالية
            txt = self._tip_text(self.tip["label"])
            if txt:
                self.tip["lbl"].config(text=txt)
            else:
                self._hide_tip()

    # ---------- زرار Send + رسالة التمب ----------
    def _report_state(self, label, kind="down"):
        r = (up_store if kind == "up" else report_store).get(label)
        return None if not r or r.get("util_wait") else ("sent" if r["sent"] else "ready")

    NEON = {"send": "#00E5FF", "edit": "#B388FF", "deact": "#FF4DA6", "act": "#39FF14", "off": "#4A5568"}

    def _neon_btn(self, cv, x1, y1, x2, y2, color, text, tag):
        rect = round_rect(cv, x1, y1, x2, y2, 8, fill=_neon_mix(color, "#07080F", 0.86), outline=color, tags=(tag,))
        txt = cv.create_text((x1 + x2) / 2, (y1 + y2) / 2, text=text, fill=color, font=("Segoe UI", 8, "bold"), tags=(tag,))
        return rect, txt

    def _neon_set(self, cv, rect, color, hover=False):
        cv.itemconfig(rect, fill=_neon_mix(color, "#07080F", 0.68 if hover else 0.86), outline=color)

    def draw_send_btn(self, cv, x1, y1, x2, y2, label, kind="down"):
        st = self._report_state(label, kind)
        if st is None:
            return
        sent = st == "sent"
        c_send, c_off = self.NEON["send"], self.NEON["off"]
        rect, txt = self._neon_btn(cv, x1, y1, x2, y2, c_off if sent else c_send, "Sent \u2713" if sent else "Send", "snd")

        def enter(ev):
            ready = self._report_state(label, kind) == "ready"
            cv.config(cursor="hand2" if ready else "")
            if ready:
                self._neon_set(cv, rect, c_send, True)
            self._show_rtip(label, cv, x1, y1, x2, y2, kind)

        def leave(ev):
            cv.config(cursor="")
            self._neon_set(cv, rect, c_send if self._report_state(label, kind) == "ready" else c_off)
            self._hide_rtip()

        def click(ev):
            if self._report_state(label, kind) != "ready":
                return
            send_report(label, kind)
            self._neon_set(cv, rect, c_off)
            cv.itemconfig(txt, text="Sent \u2713", fill=c_off)
            cv.config(cursor="")

        cv.tag_bind("snd", "<Enter>", enter)
        cv.tag_bind("snd", "<Leave>", leave)
        cv.tag_bind("snd", "<Button-1>", click)

    def draw_toggle_btn(self, cv, x1, y1, x2, y2, label, mode):
        """Deactivate (بيسأل الاول) / Activate."""
        act = mode == "activate"
        color = self.NEON["act" if act else "deact"]
        rect, _ = self._neon_btn(cv, x1, y1, x2, y2, color, "Activate" if act else "Deactivate", "tgl")

        def enter(ev):
            cv.config(cursor="hand2")
            self._neon_set(cv, rect, color, True)

        def leave(ev):
            cv.config(cursor="")
            self._neon_set(cv, rect, color)

        def click(ev):
            self._hide_rtip()
            if act:
                self.root.after(1, lambda: self._toggle(label, False))
            else:
                self.root.after(1, lambda: self.ask_yes_no(
                    "Deactivate", f"Deactivate {label}?\n\nNothing will be sent for it (Down, Up or alerts) "
                                  f"until you press Activate again.", lambda: self._toggle(label, True)))

        cv.tag_bind("tgl", "<Enter>", enter)
        cv.tag_bind("tgl", "<Leave>", leave)
        cv.tag_bind("tgl", "<Button-1>", click)

    def _toggle(self, label, on):
        set_muted(label, on)
        self.sig = None
        self.refresh()

    def ask_yes_no(self, title, msg, on_yes):
        tk = self.tk
        top = tk.Toplevel(self.root)
        top.title(title)
        top.configure(bg=self.BG)
        top.attributes("-topmost", True)
        top.resizable(False, False)
        tk.Label(top, text=msg, bg=self.BG, fg="white", font=("Segoe UI", 11), justify="left",
                 wraplength=340).pack(padx=22, pady=(20, 14))
        row = tk.Frame(top, bg=self.BG)
        row.pack(pady=(0, 18))

        def no(_=None):
            try:
                top.destroy()
            except Exception:
                pass

        def yes(_=None):
            no()
            on_yes()

        tk.Button(row, text="Yes", command=yes, bg="#FF1744", fg="white", activebackground="#FF4569",
                  activeforeground="white", relief="flat", bd=0, padx=26, pady=5,
                  font=("Segoe UI", 10, "bold"), cursor="hand2").pack(side="left", padx=6)
        tk.Button(row, text="No", command=no, bg="#16203A", fg="white", activebackground="#1B2A44",
                  activeforeground="white", relief="flat", bd=0, padx=26, pady=5,
                  font=("Segoe UI", 10), cursor="hand2").pack(side="left", padx=6)
        top.protocol("WM_DELETE_WINDOW", no)
        top.bind("<Escape>", no)
        top.update_idletasks()
        w, h = top.winfo_reqwidth(), top.winfo_reqheight()
        top.geometry(f"+{(top.winfo_screenwidth() - w) // 2}+{max(20, (top.winfo_screenheight() - h) // 3)}")
        top.focus_force()

    def draw_edit_btn(self, cv, x1, y1, x2, y2, label, kind="down"):
        st = self._report_state(label, kind)
        if st is None:
            return
        ready = st == "ready"
        color = self.NEON["edit"] if ready else self.NEON["off"]
        rect, _ = self._neon_btn(cv, x1, y1, x2, y2, color, "Edit", "edt")
        if not ready:
            return

        def enter(ev):
            cv.config(cursor="hand2")
            self._neon_set(cv, rect, color, True)

        def leave(ev):
            cv.config(cursor="")
            self._neon_set(cv, rect, color)

        def click(ev):
            self._hide_rtip()
            self.open_editor(label, kind)

        cv.tag_bind("edt", "<Enter>", enter)
        cv.tag_bind("edt", "<Leave>", leave)
        cv.tag_bind("edt", "<Button-1>", click)

    def open_editor(self, label, kind="down"):
        """نافذة تعديل محتوى التمب؛ اللي بتحفظه هو اللي هيتبعت لما تدوس Send."""
        r = (up_store if kind == "up" else report_store).get(label)
        if not r or r["sent"]:
            return
        old = self.editors.get((label, kind))
        if old is not None:
            try:
                old.lift()
                old.focus_force()
                return
            except Exception:
                self.editors.pop((label, kind), None)
        tk = self.tk
        top = tk.Toplevel(self.root)
        self.editors[(label, kind)] = top
        top.title(f"Edit report - {label}" + (" (Up)" if kind == "up" else ""))
        top.configure(bg=self.BG)
        top.attributes("-topmost", True)
        tk.Label(top, text=f"Edit {'Up' if kind == 'up' else 'Down'} report  \u2022  {label}", bg=self.BG, fg="white",
                 font=("Segoe UI", 12, "bold")).pack(anchor="w", padx=14, pady=(12, 4))
        box = tk.Text(top, width=54, height=14, bg=self.CARD, fg="white", insertbackground="white", bd=0,
                      font=("Consolas", 11), padx=12, pady=10, undo=True, wrap="word", highlightthickness=0)
        box.insert("1.0", r["text"].replace("```", "").strip("\n"))
        box.pack(fill="both", expand=True, padx=14, pady=(0, 8))
        row = tk.Frame(top, bg=self.BG)
        row.pack(fill="x", padx=14, pady=(0, 12))

        def close(_=None):
            self.editors.pop((label, kind), None)
            try:
                top.destroy()
            except Exception:
                pass

        def save(_=None):
            cur = (up_store if kind == "up" else report_store).get(label)
            if cur and not cur["sent"]:
                cur["text"] = "```\n" + box.get("1.0", "end").rstrip("\n") + "\n```\n"
                cur["edited"] = True
            close()

        tk.Button(row, text="Save", command=save, bg="#00B8D4", fg="white", activebackground="#00E5FF",
                  activeforeground="white", relief="flat", bd=0, padx=22, pady=5,
                  font=("Segoe UI", 10, "bold"), cursor="hand2").pack(side="right")
        tk.Button(row, text="Cancel", command=close, bg="#16203A", fg="white", activebackground="#1B2A44",
                  activeforeground="white", relief="flat", bd=0, padx=18, pady=5,
                  font=("Segoe UI", 10), cursor="hand2").pack(side="right", padx=(0, 8))
        top.protocol("WM_DELETE_WINDOW", close)
        top.bind("<Escape>", close)
        top.bind("<Control-Return>", save)
        top.update_idletasks()
        w, h = top.winfo_reqwidth(), top.winfo_reqheight()
        top.geometry(f"+{(top.winfo_screenwidth() - w) // 2}+{max(20, (top.winfo_screenheight() - h) // 3)}")
        box.focus_set()

    def _show_rtip(self, label, cv, x1, y1, x2, y2, kind="down"):
        """رسالة التمب جنب الزرار، بتظهر بحركة انسيابية (fade + slide)."""
        self._hide_rtip()
        r = (up_store if kind == "up" else report_store).get(label)
        if not r:
            return
        tk = self.tk
        win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.attributes("-alpha", 0.0)
        frame = tk.Frame(win, bg=self.CARD, highlightbackground="#00E5FF", highlightthickness=1)
        frame.pack()
        tk.Label(frame, text=r["text"].replace("```", "").strip(), justify="left", anchor="nw", bg=self.CARD, fg="white",
                 font=("Consolas", 10), padx=14, pady=10).pack()
        win.update_idletasks()
        tw, th = win.winfo_reqwidth(), win.winfo_reqheight()
        sh = win.winfo_screenheight()
        x = cv.winfo_rootx() + int(x1) - tw - 12
        if x < 4:
            x = cv.winfo_rootx() + int(x2) + 12
        y = min(max(4, cv.winfo_rooty() + int((y1 + y2) / 2) - th // 2), max(4, sh - th - 50))
        win.geometry(f"+{x + 16}+{y}")
        self.rtip = {"win": win, "job": None}

        def step(a=0.0, dx=16.0):
            if not self.rtip or self.rtip["win"] is not win:
                return
            a = min(0.97, a + 0.14)
            try:
                win.attributes("-alpha", a)
                win.geometry(f"+{x + int(dx)}+{y}")
            except Exception:
                return
            if a < 0.97:
                self.rtip["job"] = win.after(16, lambda: step(a, dx * 0.6))

        step()

    def _hide_rtip(self):
        t = getattr(self, "rtip", None)
        if t:
            try:
                if t.get("job"):
                    t["win"].after_cancel(t["job"])
            except Exception:
                pass
            try:
                t["win"].destroy()
            except Exception:
                pass
            self.rtip = None

    def _tip_text(self, label):
        for l, e in visible_items():
            if l == label and e.get("members"):
                now = datetime.now()
                ms = sorted(e["members"], key=lambda m: int(re.sub(r"\D", "", m[0]) or 0))
                lines = [f"{label}  \u2022  {len(ms)} LRs", ""]
                show_mtx = any(m_[3] for m_ in ms)
                for lab, st, since, mtx in ms[:TIP_MAX_LINES]:
                    if st == "red":
                        status = f"Down {fmt_dur((now - since).total_seconds())}"
                    elif st == "orange":
                        status = "cleared (confirming)"
                    else:
                        status = "recovered"
                    lines.append(f"{_report_name(lab):<10}" + (f"{mtx or '-':<6}" if show_mtx else "") + status)
                if len(ms) > TIP_MAX_LINES:
                    lines.append(f"+ {len(ms) - TIP_MAX_LINES} more")
                return "\n".join(lines)
        return None

    def _show_tip(self, label, ev):
        txt = self._tip_text(label)
        if not txt:
            return
        self._hide_tip()
        tk = self.tk
        win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        frame = tk.Frame(win, bg=self.CARD, highlightbackground="#00E5FF", highlightthickness=1)
        frame.pack()
        lbl = tk.Label(frame, text=txt, justify="left", anchor="nw", bg=self.CARD, fg="white",
                       font=("Consolas", 10), padx=14, pady=10)
        lbl.pack()
        self.tip = {"win": win, "lbl": lbl, "label": label}
        self._move_tip(ev)

    def _move_tip(self, ev):
        if not self.tip:
            return
        win = self.tip["win"]
        win.update_idletasks()
        tw, th = win.winfo_reqwidth(), win.winfo_reqheight()
        sh = win.winfo_screenheight()
        x = ev.x_root - tw - 16                      # على شمال المؤشر (البوكس غالبا على يمين الشاشة)
        if x < 4:
            x = ev.x_root + 24
        y = min(max(4, ev.y_root - 16), max(4, sh - th - 50))
        win.geometry(f"+{x}+{y}")

    def _hide_tip(self):
        if self.tip:
            try:
                self.tip["win"].destroy()
            except Exception:
                pass
            self.tip = None

    def build_flap_rows(self):
        tk = self.tk
        self._hide_tip()
        self._hide_rtip()
        for child in self.body.winfo_children():
            child.destroy()
        self.sub_items = {}
        self.dots = []
        for rec in flap_history:
            self.add_flap_row(rec)
        tk.Frame(self.body, bg=self.BG, height=8).pack()
        self.scroll.update()

    def add_flap_row(self, rec):
        """صف في history الفلابنج: Copy بينسخ LR + rate، Show بيفتح النافذة تاني."""
        tk, info = self.tk, rec["info"]
        W, H = WIDGET_WIDTH - 18, 80
        cv = tk.Canvas(self.body, width=W, height=H, bg=self.BG, highlightthickness=0, bd=0)
        cv.pack(padx=8, pady=(8, 0))
        round_rect(cv, 0, 0, W, H, 14, fill=self.CARD, outline=_neon_mix("#FF1744", self.BG, 0.5))
        round_rect(cv, 10, 14, 15, H - 14, 2, fill="#FF1744", outline="")
        cv.create_text(26, 20, text=f"\u26a0  {info['n']} LINKS FLAPPED", anchor="w", fill="white", font=("Segoe UI", 12, "bold"))
        cv.create_text(26, 42, text=f"{info['t0']:%d/%m %H:%M:%S} \u2192 {info['t1']:%H:%M:%S}  \u2022  {info['area']}",
                       anchor="w", fill="#FF9EB5", font=("Segoe UI", 9))
        names = ", ".join(lr for lr, _ in info["lrs"])
        cv.create_text(26, 62, text=names if len(names) <= 58 else names[:55] + "...", anchor="w", fill="#B0BEC5", font=("Segoe UI", 9))
        txt = "\n".join(f"{lr} {rate}".rstrip() for lr, rate in info["lrs"])

        def btn(x0, x1, text, color, cmd):
            tag = f"b{x0}"
            r = round_rect(cv, x0, 10, x1, 32, 8, fill=color, outline="", tags=(tag,))
            t = cv.create_text((x0 + x1) / 2, 21, text=text, fill="white", font=("Segoe UI", 9, "bold"), tags=(tag,))
            cv.tag_bind(tag, "<Button-1>", lambda ev: cmd(t))
            cv.tag_bind(tag, "<Enter>", lambda ev: cv.config(cursor="hand2"))
            cv.tag_bind(tag, "<Leave>", lambda ev: cv.config(cursor=""))

        def copy(t):
            self.root.clipboard_clear()
            self.root.clipboard_append(txt)
            self.root.update()
            cv.itemconfig(t, text="\u2713 Copied")
            self.root.after(1500, lambda: cv.itemconfig(t, text="Copy"))

        def show(t):
            if self.popup is not None:
                try:
                    self.popup.destroy()
                except Exception:
                    pass
                self.popup = None
            self.show_flap_popup(info)

        btn(W - 92, W - 14, "Copy", "#00B8D4", copy)
        btn(W - 176, W - 98, "Show", "#3949AB", show)

    def build_rows(self, items):
        tk = self.tk
        self._hide_tip()
        self._hide_rtip()
        for child in self.body.winfo_children():
            child.destroy()
        self.sub_items = {}
        self.dots = []
        if not items:
            tk.Label(self.body, text="\u2713  All clear", bg=self.BG, fg=self.GREEN_L,
                     font=("Segoe UI", 11, "bold")).pack(padx=14, pady=14)
        for label, e in items:
            self.add_row(label, e)
        tk.Frame(self.body, bg=self.BG, height=8).pack()
        self.scroll.update()

    def add_row(self, label, e):
        """كارت بحواف انسيابية مرسوم على Canvas."""
        tk = self.tk
        st = e["state"]
        W = WIDGET_WIDTH - 18
        H = 60 if st in ("red", "muted") else 80
        accent = {"red": self.RED, "orange": self.ORANGE, "green": self.GREEN, "muted": "#4A5568"}[st]
        cv = tk.Canvas(self.body, width=W, height=H, bg=self.BG, highlightthickness=0, bd=0)
        cv.pack(padx=8, pady=(8, 0))
        round_rect(cv, 0, 0, W, H, 14, fill=self.CARD if st != "muted" else "#0A0D16",
                   outline=_neon_mix(accent, self.BG, 0.5))
        round_rect(cv, 10, 14, 15, H - 14, 2, fill=accent, outline="")
        cv.create_text(26, 22, text=label, anchor="w", fill="white" if st != "muted" else "#5C6B80",
                       font=("Segoe UI", 13, "bold"))
        members = e.get("members")
        pre = f"{len(members)} LRs  \u2022  " if members else ""
        if members:                      # صف مجمّع: لما تحط الماوس عليه بتظهر الـ LR اللي واقعة تحته
            cv.bind("<Enter>", lambda ev, l=label: self._show_tip(l, ev))
            cv.bind("<Motion>", lambda ev: self._move_tip(ev))
            cv.bind("<Leave>", lambda ev: self._hide_tip())

        if st == "red":
            sub = cv.create_text(26, 44, text="", anchor="w", fill=self.RED_L, font=("Segoe UI", 9))
            self.sub_items[label] = (cv, sub)
            dot = cv.create_text(W - 22, H / 2, text="\u25cf", fill=self.RED, font=("Segoe UI", 14))
            self.dots.append((cv, dot))
            if not members:
                self.draw_send_btn(cv, W - 92, 11, W - 42, 31, label)      # فوق على يمين سطر الاسم، بعيد عن سطر الوقت
                self.draw_edit_btn(cv, W - 132, 11, W - 98, 31, label)
                self.draw_toggle_btn(cv, W - 196, 11, W - 138, 31, label, "deactivate")
        elif st == "orange":
            sub = cv.create_text(26, 44, text="", anchor="w", fill=self.ORANGE_L, font=("Segoe UI", 9))
            self.sub_items[label] = (cv, sub)
            cv.create_text(26, 63, text=f"{pre}Down since {fmt_clock(e['since'])}", anchor="w",
                           fill="#B0BEC5", font=("Segoe UI", 9))
            cv.create_text(W - 22, H / 2, text="\u25cf", fill=self.ORANGE, font=("Segoe UI", 14))
            if not members:
                self.draw_send_btn(cv, W - 92, 11, W - 42, 31, label)      # فوق على يمين سطر الاسم، بعيد عن سطر الوقت
                self.draw_edit_btn(cv, W - 132, 11, W - 98, 31, label)
                self.draw_toggle_btn(cv, W - 196, 11, W - 138, 31, label, "deactivate")
        elif st == "muted":
            cv.create_text(26, 44, text=f"Deactivated  \u2022  down since {fmt_clock(e['since'])}", anchor="w",
                           fill="#4C5A70", font=("Segoe UI", 9))
            self.draw_toggle_btn(cv, W - 196, 11, W - 138, 31, label, "activate")
        else:
            cv.create_text(26, 44, text=f"{pre}Recovered \u2022 was down {fmt_dur(e['down_secs'])}", anchor="w",
                           fill=self.GREEN_L, font=("Segoe UI", 9))
            cv.create_text(26, 63, text=f"{fmt_clock(e['since'])}  \u2192  {fmt_clock(e['recovered_at'])}",
                           anchor="w", fill="#B0BEC5", font=("Segoe UI", 9))
            cx, cy = W - 34, H / 2
            S = 34
            layers_n = [(circle_in(S / 2, S / 2, S / 2 - 0.5), _hex_rgb(self.GREEN)),
                        (check_in(S / 2, S / 2, s=1.0, w=2.6), (255, 255, 255))]
            layers_h = [(circle_in(S / 2, S / 2, S / 2 - 0.5), _hex_rgb(self.GREEN_L)),
                        (check_in(S / 2, S / 2, s=1.0, w=2.6), (255, 255, 255))]
            img_n = self._img(("chk", "n"), S, layers_n, _hex_rgb(self.CARD))
            img_h = self._img(("chk", "h"), S, layers_h, _hex_rgb(self.CARD))
            if not members:
                self.draw_send_btn(cv, W - 104, 10, W - 56, 30, label, "up")
                self.draw_edit_btn(cv, W - 142, 10, W - 108, 30, label, "up")
            item = cv.create_image(cx, cy, image=img_n, tags=("chk",))
            cv.tag_bind("chk", "<Button-1>", lambda ev, l=label: self.root.after(1, lambda: self.on_dismiss(l)))
            cv.tag_bind("chk", "<Enter>", lambda ev: (cv.config(cursor="hand2"), cv.itemconfig(item, image=img_h)))
            cv.tag_bind("chk", "<Leave>", lambda ev: (cv.config(cursor=""), cv.itemconfig(item, image=img_n)))

    def on_dismiss(self, label):
        dismiss(label)
        self.sig = None
        self.refresh()

    def apply_geometry(self):
        """يظبط الحجم (بوكس او علامة صغيرة) ويحافظ على المكان."""
        self.root.update_idletasks()
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        if self.collapsed:
            w = h = BUBBLE_SIZE
        else:
            w, h = WIDGET_WIDTH, self.root.winfo_reqheight()
        if self.pos is None:
            self.pos = (sw - WIDGET_WIDTH - 14, 70)
        x, y = self.pos
        x = max(0, min(x, sw - w))
        y = max(0, min(y, sh - h - BOTTOM_MARGIN))
        self.pos = (x, y)
        self.cur_size = (w, h)
        self.root.geometry(f"{w}x{h}+{x}+{y}")

    # ---------- الدورة (كل ثانية) ----------
    def tick(self):
        try:
            self.refresh()
        except Exception:
            log_exc()
        try:
            self.check_alerts()
        except Exception:
            log_exc()
        self.root.after(1000, self.tick)

    def check_alerts(self):
        if self.popup is None and not self.page_alerts.empty():      # صفحة مونيتور اتقفلت/علقت: دايما بتظهر (حتى لو الجرس مقفول، من غير صوت)
            latest = {}
            while True:
                try:
                    for name, problem, since in self.page_alerts.get_nowait():
                        latest[name] = (name, problem, since)
                except queue.Empty:
                    break
            if latest:
                try:
                    self.show_page_popup(list(latest.values()))
                except Exception as e:
                    log("Page popup error:", repr(e))
                    log_exc()
                    self.popup = None
                    stop_sound()
                    threading.Thread(target=msgbox, args=("\n".join(f"{n} - {p}" for n, p, _ in latest.values()),
                                                          "NCE Watch - monitor page problem", True), daemon=True).start()
                return
        if not ALERTS_ON:
            while not self.flap_alerts.empty():
                try:
                    self.flap_alerts.get_nowait()
                except queue.Empty:
                    break
        if ALERTS_ON and self.popup is None and not self.flap_alerts.empty():
            try:
                info = self.flap_alerts.get_nowait()      # واحد واحد: اللي بعده بيظهر لما تقفل ده
            except queue.Empty:
                info = None
            if info:
                try:
                    self.show_flap_popup(info)
                except Exception as e:
                    log("Flap popup error:", repr(e))
                    log_exc()
                    self.popup = None
                    stop_sound()
                return
        if not ALERTS_ON:
            while True:               # وهو موقوف: بنفضي الطابور من غير ما نعرض حاجة
                try:
                    self.alerts.get_nowait()
                except queue.Empty:
                    break
            return
        if self.popup is not None:
            return
        items = []
        while True:
            try:
                items += self.alerts.get_nowait()
            except queue.Empty:
                break
        if items:
            try:
                self.show_popup(items)
            except Exception as e:
                log("Popup error:", repr(e))
                log_exc()
                self.popup = None
                stop_sound()
                fallback_notify(items)

    # ---------- رسالة التنبيه (الاسم والرقم بس) ----------
    def show_popup(self, items):
        items = sorted(items, key=lambda it: it[2], reverse=True)      # الاحدث فوق
        tk = self.tk
        top = tk.Toplevel(self.root)
        self.popup = top
        top.title("NCE Alarm")
        top.configure(bg=self.BG)
        top.attributes("-topmost", True)
        top.resizable(False, False)

        def close(_=None):
            if self.popup is top:
                self.popup = None
            stop_sound()
            self._hide_rtip()
            try:
                top.destroy()
            except Exception:
                pass

        top.protocol("WM_DELETE_WINDOW", close)

        header = tk.Frame(top, bg="#FF1744")
        header.pack(fill="x")
        tk.Label(header, text="\u26a0  LINK DOWN", bg="#FF1744", fg="white",
                 font=("Segoe UI", 20, "bold")).pack(padx=24, pady=(18, 2), anchor="w")
        tk.Label(header, text=f"Down more than {ALERT_AFTER_MINUTES} min  \u2022  {datetime.now():%H:%M:%S}",
                 bg="#FF1744", fg="#FF9EB5", font=("Segoe UI", 10)).pack(padx=24, pady=(0, 16), anchor="w")

        body = tk.Frame(top, bg=self.BG)
        body.pack(fill="both", padx=10, pady=14)
        CW = 424
        sl = ScrollList(tk, body, CW + 16, self.BG,
                        lambda: max(160, min(POPUP_LIST_MAX, top.winfo_screenheight() - 360)))
        sl.frame.pack()
        for minutes, label, since in items:
            cv = tk.Canvas(sl.inner, width=CW, height=84, bg=self.BG, highlightthickness=0, bd=0)
            cv.pack(pady=5)
            round_rect(cv, 0, 0, CW, 84, 18, fill=self.CARD, outline="")
            round_rect(cv, 12, 16, 18, 68, 3, fill=self.RED, outline="")
            cv.create_text(32, 34, text=label, anchor="w", fill="white", font=("Segoe UI", 22, "bold"))
            cv.create_text(32, 63, text=f"Down for {minutes:.0f} min  \u2022  since {fmt_clock(since)}", anchor="w",
                           fill="#FFC107", font=("Segoe UI", 11))
            self.draw_send_btn(cv, CW - 80, 14, CW - 16, 36, label)
            self.draw_edit_btn(cv, CW - 122, 14, CW - 86, 36, label)
        sl.update()

        bc = tk.Canvas(top, width=CW, height=50, bg=self.BG, highlightthickness=0, bd=0)
        bc.pack(padx=18, pady=(0, 18))
        brect = round_rect(bc, 0, 0, CW, 50, 18, fill=self.GREEN_D, outline="", tags=("ok",))
        bc.create_text(CW / 2, 25, text="OK  \u2013  I saw it", fill="white", font=("Segoe UI", 13, "bold"),
                       tags=("ok",))
        bc.tag_bind("ok", "<Button-1>", close)
        bc.tag_bind("ok", "<Enter>", lambda ev: (bc.config(cursor="hand2"), bc.itemconfig(brect, fill=self.GREEN)))
        bc.tag_bind("ok", "<Leave>", lambda ev: (bc.config(cursor=""), bc.itemconfig(brect, fill=self.GREEN_D)))
        for key in ("<Return>", "<space>", "<Escape>"):
            top.bind(key, close)

        flag = {"on": True}

        def pulse():
            if self.popup is not top:
                return
            c = "#FF1744" if flag["on"] else "#7A0A24"
            flag["on"] = not flag["on"]
            for w in (header, *header.winfo_children()):
                w.config(bg=c)
            top.after(500, pulse)

        pulse()
        top.update_idletasks()
        w, h = 460, top.winfo_reqheight()
        x = (top.winfo_screenwidth() - w) // 2
        y = max(20, (top.winfo_screenheight() - h) // 3)
        top.geometry(f"{w}x{h}+{x}+{y}")
        round_window(top)
        top.deiconify()
        top.lift()
        top.focus_force()
        start_sound()

    # ---------- نافذة الفلابنج ----------
    def show_page_popup(self, items):
        tk = self.tk
        top = tk.Toplevel(self.root)
        self.popup = top
        top.title("NCE Watch - monitor page problem")
        top.configure(bg=self.BG)
        top.attributes("-topmost", True)
        top.resizable(False, False)
        HOT, DIM = "#FF9100", "#8A4B00"

        def close(_=None):
            if self.popup is top:
                self.popup = None
            stop_sound()
            try:
                top.destroy()
            except Exception:
                pass

        top.protocol("WM_DELETE_WINDOW", close)
        header = tk.Frame(top, bg=HOT)
        header.pack(fill="x")
        n = len(items)
        tk.Label(header, text=f"\u26a0  MONITOR PAGE PROBLEM" if n == 1 else f"\u26a0  {n} MONITOR PAGES HAVE A PROBLEM",
                 bg=HOT, fg="white", font=("Segoe UI", 18, "bold")).pack(padx=24, pady=(18, 2), anchor="w")
        tk.Label(header, text="Alarms from these pages are NOT being monitored  \u2022  " + f"{datetime.now():%H:%M:%S}",
                 bg=HOT, fg="#3A1D00", font=("Segoe UI", 10, "bold")).pack(padx=24, pady=(0, 14), anchor="w")

        body = tk.Frame(top, bg=self.BG)
        body.pack(fill="both", padx=14, pady=12)
        for name, problem, since in sorted(items)[:8]:
            card = tk.Frame(body, bg=self.CARD)
            card.pack(fill="x", pady=4)
            tk.Frame(card, bg=HOT, width=6).pack(side="left", fill="y")
            col = tk.Frame(card, bg=self.CARD)
            col.pack(side="left", fill="x", expand=True, padx=12, pady=8)
            tk.Label(col, text=name, bg=self.CARD, fg="white", font=("Segoe UI", 13, "bold"), anchor="w",
                     wraplength=380, justify="left").pack(fill="x")
            tk.Label(col, text=f"{problem}  \u2022  since {since:%H:%M}", bg=self.CARD, fg=self.ORANGE_L,
                     font=("Segoe UI", 10), anchor="w", wraplength=380, justify="left").pack(fill="x")
        if n > 8:
            tk.Label(body, text=f"+ {n - 8} more", bg=self.BG, fg="#8A93A6", font=("Segoe UI", 10)).pack(anchor="w")
        tk.Label(top, text="Open it again in the monitor Chrome window.", bg=self.BG, fg="#8A93A6",
                 font=("Segoe UI", 10)).pack(padx=18, anchor="w")

        CW = 424
        bc = tk.Canvas(top, width=CW, height=50, bg=self.BG, highlightthickness=0, bd=0)
        bc.pack(padx=18, pady=(10, 18))
        brect = round_rect(bc, 0, 0, CW, 50, 18, fill=self.GREEN_D, outline="", tags=("ok",))
        bc.create_text(CW / 2, 25, text="OK  \u2013  I saw it", fill="white", font=("Segoe UI", 13, "bold"), tags=("ok",))
        bc.tag_bind("ok", "<Button-1>", close)
        bc.tag_bind("ok", "<Enter>", lambda ev: (bc.config(cursor="hand2"), bc.itemconfig(brect, fill=self.GREEN)))
        bc.tag_bind("ok", "<Leave>", lambda ev: (bc.config(cursor=""), bc.itemconfig(brect, fill=self.GREEN_D)))
        for key in ("<Return>", "<space>", "<Escape>"):
            top.bind(key, close)

        flag = {"on": True}

        def pulse():
            if self.popup is not top:
                return
            c = HOT if flag["on"] else DIM
            flag["on"] = not flag["on"]
            for w in (header, *header.winfo_children()):
                w.config(bg=c)
            top.after(500, pulse)

        pulse()
        top.update_idletasks()
        w, h = 460, top.winfo_reqheight()
        top.geometry(f"{w}x{h}+{(top.winfo_screenwidth() - w) // 2}+{max(20, (top.winfo_screenheight() - h) // 3)}")
        round_window(top)
        top.deiconify()
        top.lift()
        top.focus_force()
        if ALERTS_ON:
            start_sound()

    def show_flap_popup(self, info):
        tk = self.tk
        top = tk.Toplevel(self.root)
        self.popup = top
        top.title("NCE LR Flapping")
        top.configure(bg=self.BG)
        top.attributes("-topmost", True)
        top.resizable(False, False)

        def close(_=None):
            if self.popup is top:
                self.popup = None
            stop_sound()
            self._hide_rtip()
            try:
                top.destroy()
            except Exception:
                pass

        top.protocol("WM_DELETE_WINDOW", close)
        header = tk.Frame(top, bg="#FF1744")
        header.pack(fill="x")
        tk.Label(header, text=f"\u26a0  {info['n']} LINKS FLAPPED", bg="#FF1744", fg="white",
                 font=("Segoe UI", 20, "bold")).pack(padx=24, pady=(18, 2), anchor="w")
        tk.Label(header, text=info["area"], bg="#FF1744", fg="#FFEA00", font=("Segoe UI", 13, "bold")).pack(padx=24, anchor="w")
        tk.Label(header, text=f"{info['t0']:%H:%M:%S} \u2192 {info['t1']:%H:%M:%S}  \u2022  {datetime.now():%H:%M:%S}",
                 bg="#FF1744", fg="#FF9EB5", font=("Segoe UI", 10)).pack(padx=24, pady=(0, 14), anchor="w")

        body = tk.Frame(top, bg=self.BG)
        body.pack(fill="both", padx=10, pady=10)
        txt = "\n".join(f"{lr} {rate}".rstrip() for lr, rate in info["lrs"])
        box = tk.Text(body, width=34, height=min(14, max(4, info["n"])), bg=self.CARD, fg="white", bd=0,
                      font=("Consolas", 13), highlightthickness=0, padx=12, pady=8)
        box.insert("1.0", txt)
        box.config(state="disabled")
        box.pack(side="left", fill="both", expand=True)
        sb = tk.Scrollbar(body, command=box.yview)
        sb.pack(side="right", fill="y")
        box.config(yscrollcommand=sb.set)

        def mkbtn(text, color, hover, cmd):
            c = tk.Canvas(top, width=424, height=46, bg=self.BG, highlightthickness=0, bd=0)
            c.pack(padx=18, pady=(0, 10))
            r = round_rect(c, 0, 0, 424, 46, 16, fill=color, outline="", tags=("b",))
            t = c.create_text(212, 23, text=text, fill="white", font=("Segoe UI", 13, "bold"), tags=("b",))
            c.tag_bind("b", "<Button-1>", lambda e: cmd(c, t))
            c.tag_bind("b", "<Enter>", lambda e: (c.config(cursor="hand2"), c.itemconfig(r, fill=hover)))
            c.tag_bind("b", "<Leave>", lambda e: (c.config(cursor=""), c.itemconfig(r, fill=color)))

        def copy(c, t):
            self.root.clipboard_clear()
            self.root.clipboard_append(txt)
            self.root.update()
            c.itemconfig(t, text="\u2713  Copied")

        mkbtn("Copy LR + rate", "#00B8D4", "#00E5FF", copy)
        mkbtn("OK  \u2013  I saw it", self.GREEN_D, self.GREEN, lambda c, t: close())
        top.bind("<Escape>", close)

        flag = {"on": True}

        def pulse():
            if self.popup is not top:
                return
            c = "#FF1744" if flag["on"] else "#7A0A24"
            flag["on"] = not flag["on"]
            for w in (header, *header.winfo_children()):
                w.config(bg=c)
            top.after(500, pulse)

        pulse()
        top.update_idletasks()
        w, h = 460, top.winfo_reqheight()
        top.geometry(f"{w}x{h}+{(top.winfo_screenwidth() - w) // 2}+{max(20, (top.winfo_screenheight() - h) // 3)}")
        round_window(top)
        top.deiconify()
        top.lift()
        top.focus_force()
        start_sound()

    def run(self):
        try:
            self.root.mainloop()
        except KeyboardInterrupt:
            pass


def fallback_notify(items):
    """لو الواجهة مش شغالة (مثلا tkinter مش متسطب): رسالة ويندوز عادية + نغمة."""
    def worker():
        start_sound()
        try:
            _fallback_message(items)
        finally:
            stop_sound()
    threading.Thread(target=worker, daemon=True).start()


def notify(items):
    if not ALERTS_ON:
        log("[muted] alert skipped:", ", ".join(l for _, l, _ in items))
        return
    if UI_INSTANCE is not None:
        UI_INSTANCE.alerts.put(items)
    else:
        fallback_notify(items)


def monitor_loop():
    first_scan = True
    started_at = time.time()
    if UTIL_ENABLED:
        util_boot.update(on=True, wait=SSH_ENABLED["v"], t0=time.time())
    while True:
        try:
            raw = collect_rows()
            src_note("alarms", "1103 API" if ROW_SRC["api"] and not ROW_SRC["dom"] else
                     (f"SCREEN (API not ready: {_API_WHY['v'][:90]})" if ROW_SRC["dom"] else "no alarm tab"))
            times = {}
            sides = {}
            links = {}
            lrinfo = {}
            ips = {}
            alarms = parse_alarms(raw, times, sides, links, lrinfo, ips)
            now = datetime.now()

            if DEBUG:
                log(f"\n[{now:%H:%M:%S}] raw rows: {len(raw)} | matched: {len(alarms)}")
                for label, line in alarms.items():
                    log(f"  - {label:<12} | sides={sorted(sides.get(label, ()))} ords={ftts_link_ords(links.get(label, []))} | {line[:120]}")

            if raw:   # لو مفيش صفوف خالص (الصفحة بتتحمل) متغيرش الحالة
                current_lines.clear()
                current_lines.update(alarms)
                current_times.clear()
                current_times.update(times)
                current_sides.clear()
                current_sides.update(sides)
                current_links.clear()
                current_links.update(links)
                current_lr.clear()
                current_lr.update(lrinfo)
                for _lb, _inf in lrinfo.items():
                    _sv = lr_saved.setdefault(_lb, {})
                    if _inf.get("mtxs"):
                        _sv["mtxs"] = sorted(_inf["mtxs"])
                    if _inf.get("hub_port"):
                        _sv["port"] = _inf["hub_port"]
                current_ips.clear()
                current_ips.update(ips)
                for _l, _d in ips.items():
                    if _d.get("hub"):
                        hub_ips[_l] = _d["hub"]
                    if _d.get("site"):
                        site_ips[_l] = _d["site"]
                update_site_hub(raw)
                update_site_mtx(raw)
                with state_lock:
                    for l, ln in alarms.items():
                        if l in muted_view:
                            muted_view[l]["line"] = ln
                new_alerts = update_entries(set(alarms) - muted, now, startup=first_scan or (time.time() - started_at) < STARTUP_WINDOW_SECONDS)
                first_scan = False
                if UTIL_ENABLED:
                    util_schedule(now)
                if DEBUG:
                    with state_lock:
                        log("  states:", {l: e["state"] for l, e in entries.items()},
                              "| green:", list(done))
                if new_alerts:
                    log(f"\n[{now:%H:%M:%S}] !!! ALERT !!!")
                    for mins, label, since in new_alerts:
                        log(f"  {label} down for {mins:.0f} min (since {fmt_clock(since)})")
                    notify(new_alerts)
        except KeyboardInterrupt:
            break
        except Exception as e:
            log("Error:", e)
            try:
                page_chrome_closed()
            except Exception:
                pass
            try:
                connect()
            except Exception:
                pass
        time.sleep(CHECK_EVERY_SECONDS)


FLAP_SCAN_FN = """
function () {
  var KEYS = [/last.?modif|modif.*(time|date)|updat.*(time|date)/i, /last.?occur|lastoccur/i, /occur|raise|arise/i, /time|date/i];
  var TSTXT = /\\d{4}-\\d{2}-\\d{2}[ T]\\d{2}:\\d{2}:\\d{2}/;
  var seen = new Set(), rows = [], scanned = 0, found = 0;
  function pad(n) { return (n < 10 ? '0' : '') + n; }
  function fmt(ms) {
    var d = new Date(ms);
    return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + ' ' + pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
  }
  function toTime(v) {
    if (typeof v === 'number') {
      if (v > 1.2e12 && v < 4.2e12) return fmt(v);
      if (v > 1.2e9 && v < 4.2e9) return fmt(v * 1000);
      return null;
    }
    if (typeof v === 'string') {
      var m = v.match(TSTXT);
      if (!m) return null;
      if (/(Z|[+-]\\d{2}:?\\d{2})$/.test(v.trim())) { var ms = Date.parse(v); if (!isNaN(ms)) return fmt(ms); }
      return m[0].replace('T', ' ');
    }
    return null;
  }
  function rowOf(rec) {
    var texts = [], times = {}, k, v, t, i;
    for (k in rec) {
      v = rec[k];
      t = toTime(v);
      if (t) { times[k] = t; continue; }
      if (typeof v === 'string' && v.length < 800) texts.push(v);
      else if (typeof v === 'number' && Math.abs(v) < 1e9) texts.push(String(v));
    }
    var keys = Object.keys(times), pick = null;
    for (i = 0; i < KEYS.length && !pick; i++) {
      var hit = keys.filter(function (x) { return KEYS[i].test(x); });
      if (hit.length) pick = hit.map(function (x) { return times[x]; }).sort().pop();
    }
    if (!pick && keys.length) pick = keys.map(function (x) { return times[x]; }).sort().pop();
    return pick ? texts.join('\\t') + '\\t' + pick : null;
  }
  for (var i = 0; i < this.length; i++) {
    try {
      var a = this[i];
      if (!a || a.length < 2 || a.length > 300000) continue;
      scanned++;
      var f = a[0];
      if (!f || typeof f !== 'object' || Array.isArray(f)) continue;
      var hit = false;
      for (var k in f) { var v = f[k]; if (typeof v === 'string' && v.indexOf('Alias=') >= 0) { hit = true; break; } }
      if (!hit) continue;
      found++;
      for (var j = 0; j < a.length; j++) {
        var rec = a[j];
        if (!rec || typeof rec !== 'object') continue;
        var row = rowOf(rec);
        if (row && !seen.has(row)) { seen.add(row); rows.push(row); }
      }
    } catch (e) {}
  }
  return { rows: rows, arrays: found, scanned: scanned };
}
"""

def flap_heap_scan(ws_url):
    """بيرجع (rows, info). بيدور في ذاكرة كل frame في التاب على قايمة الـ alarms الكاملة."""
    ws = WebSocketClient(ws_url, timeout=120)
    state = {"id": 0, "contexts": []}

    def call(method, params=None):
        state["id"] += 1
        mid = state["id"]
        ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(ws.recv())
            if msg.get("method") == "Runtime.executionContextCreated":
                state["contexts"].append(msg["params"]["context"])
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(msg["error"].get("message", "CDP error"))
                return msg.get("result", {})

    rows, info = [], []
    try:
        call("Runtime.enable")
        for ctx in state["contexts"]:
            aux = ctx.get("auxData") or {}
            origin = ctx.get("origin", "")
            if aux.get("isDefault") is False or origin.startswith(("chrome-extension", "devtools")):
                continue
            try:
                proto = call("Runtime.evaluate", {"expression": "Array.prototype", "contextId": ctx["id"]})["result"]["objectId"]
                arrs = call("Runtime.queryObjects", {"prototypeObjectId": proto, "objectGroup": "flapscan"})["objects"]["objectId"]
                res = call("Runtime.callFunctionOn", {"objectId": arrs, "functionDeclaration": FLAP_SCAN_FN,
                                                      "returnByValue": True, "objectGroup": "flapscan"})
                if "exceptionDetails" in res:
                    raise RuntimeError("scan error in page")
                val = res.get("result", {}).get("value") or {}
                rows += val.get("rows", [])
                info.append({"frame": origin[:50], "arrays_with_alarms": val.get("arrays", 0),
                             "arrays_scanned": val.get("scanned", 0), "rows": len(val.get("rows", []))})
            except Exception as e:
                info.append({"frame": origin[:50], "error": str(e)[:100]})
        try:
            call("Runtime.releaseObjectGroup", {"objectGroup": "flapscan"})
            call("Runtime.disable")
        except Exception:
            pass
    finally:
        ws.close()
    return rows, info


_FLAP_TS_ISO = re.compile(r"(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})")
_FLAP_TS_DMY = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{4})[ ,]+(\d{1,2}):(\d{2}):(\d{2})")     # dd/mm/yyyy hh:mm:ss
_FLAP_LR_RE = re.compile(r"(?<![A-Za-z0-9])LR[\s_\-]?(\d{1,6})(?![0-9])", re.IGNORECASE)
_FLAP_RATE_RE = re.compile(r"(?<![A-Za-z0-9])((?:\d{1,2}\s?[xX]\s?)?\d{1,3})\s?G(?:E|bps|b)?(?![A-Za-z0-9])", re.IGNORECASE)


def flap_parse_times(text):
    out = []
    for m in _FLAP_TS_ISO.finditer(text):
        try:
            out.append(datetime(*map(int, m.groups())))
        except ValueError:
            pass
    for m in _FLAP_TS_DMY.finditer(text):
        d, mo, y, h, mi, s = map(int, m.groups())
        try:
            out.append(datetime(y, mo, d, h, mi, s))
        except ValueError:
            pass
    return out


def flap_alias_of(text):
    m = re.search(r"Alias=(.*?)(?:\s+If\s+Memo|\s*$)", text)
    return m.group(1).strip() if m else ""


def flap_find_rate(text):
    """الـ rate من اسم الـ alarm (To-Dallah-1G-LR1954 => 1G). 25GE / GE16 بيتتجاهلوا (دول بورتات)."""
    base = flap_alias_of(text) or _FLAP_TS_ISO.sub(" ", _FLAP_TS_DMY.sub(" ", text))
    m = _FLAP_RATE_RE.search(base)
    return re.sub(r"\s", "", m.group(1)).lower() + "G" if m else ""


def flap_cells(text):
    text = str(text)
    return [c.strip() for c in (text.split("\t") if "\t" in text else text.splitlines())]


def flap_time_column(rows):
    """لو لقى صف العناوين (Severity / Alarm Source ...) بيرجع (رقم عمود Last Modified، عدد الاعمدة)."""
    for r in rows:
        cells = flap_cells(r)
        low = [c.lower() for c in cells]
        if any("severity" in c for c in low) and any("alarm source" in c for c in low):
            for key in FLAPMON_TIME_COLUMNS:
                for i, c in enumerate(low):
                    if key in c:
                        return i, len(cells), key
    return None


def flap_parse_rows(rows, mode=None, use_header=True):
    """[{lr, rate, when}] لكل صف فيه LR ووقت. الوقت من عمود Last Modified لو اتلاقى، وإلا اخر وقت في الصف."""
    mode = mode or FLAPMON_TIME_MODE
    col = flap_time_column(rows) if use_header else None     # بعد الاسكرول الخلايا بتتجمع فمفيش ترتيب اعمدة ثابت
    out = []
    for text in rows:
        cells = flap_cells(text)
        line = " | ".join(c for c in cells if c)
        lm = _FLAP_LR_RE.search(flap_alias_of(line) or line)
        if not lm:
            continue
        times = []
        if col and len(cells) == col[1]:
            times = flap_parse_times(cells[col[0]])
        if not times:
            times = flap_parse_times(line)
        if not times:
            continue
        kind, code = row_node(line)
        rate = flap_find_rate(line)
        alias_hub = flap_hub_name(flap_alias_of(line) or line)
        te_hub = te_link_hub(int(lm.group(1)), alias_hub, rate, line)        # اسم الهاب من شيت all TE links (End B)
        out.append({"lr": "LR" + str(int(lm.group(1))), "rate": rate,
                    "mtx": code if kind == "mtx" else "",
                    "hub": te_hub or alias_hub, "region": (hub_region(te_hub) if te_hub else "") or hub_region(alias_hub),
                    "when": min(times) if mode == "first" else max(times)})
    return out


def flap_find_bursts(events, min_lrs=None, window=None):
    """مجموعات فيها اكتر من min_lrs LR مختلفين وكل اوقاتهم جوه نافذة window ثانية."""
    min_lrs = FLAPMON_MIN_LRS if min_lrs is None else min_lrs
    window = FLAPMON_WINDOW_SECONDS if window is None else window
    ev = sorted(events, key=lambda e: e["when"])
    bursts, i = [], 0
    while i < len(ev):
        t0, j = ev[i]["when"], i
        while j < len(ev) and (ev[j]["when"] - t0).total_seconds() <= window:
            j += 1
        grp = ev[i:j]
        if len({e["lr"] for e in grp}) > min_lrs:
            bursts.append(grp)
            i = j
        else:
            i += 1
    merged = []                          # فلاب طويل اتقسم على اكتر من نافذة: بنضمّ النوافذ القريبة (<= FLAPMON_SETTLE_SECONDS) في واحد
    for b in bursts:
        if merged and (min(e["when"] for e in b) - max(e["when"] for e in merged[-1])).total_seconds() <= FLAPMON_SETTLE_SECONDS:
            merged[-1] = merged[-1] + b
        else:
            merged.append(b)
    return merged


def flap_format_report(grp, rate_map, area=""):
    lrs = sorted({e["lr"] for e in grp}, key=lambda x: int(x[2:]))
    t0, t1 = min(e["when"] for e in grp), max(e["when"] for e in grp)
    lines = ["", "=" * 50,
             f"LR FLAPPING - {len(lrs)} LRs - {t0:%Y-%m-%d %H:%M:%S} -> {t1:%H:%M:%S} ({int((t1 - t0).total_seconds())} s)",
             "-" * 50]
    if area:
        lines.append(area)
    lines += [f"{lr} {rate_map.get(lr) or ' '}" for lr in lrs]
    lines += ["=" * 50, ""]
    return "\n".join(lines)


_flap_reported = {}      # بداية النافذة -> عدد الـ LRs اللي اتطبعوا (عشان منكررش نفس الريبورت)


# ---------------- TX Regions (من شيت HUB_Regions*.xlsx اللي جنب الكود) ----------------
HUB_REGIONS_PATTERN = "HUB_Regions*.xlsx"        # اسم الشيت (بيدوّر على اي ملف بيبدأ بكده جنب الكود، والأحدث هو اللي بيتاخد)
_REGION_CANON = {"delta": "Delta", "upper": "Upper", "cairo": "Cairo", "giza": "Giza", "alex & nc": "Alex & NC", "new capital": "New Capital"}
_hub_reg = {"keys": None, "warned": False, "unknown": set()}


def read_xlsx_rows(path):
    """اول شيت في ملف xlsx من غير اي مكتبة: [{"A": ..., "B": ...}, ...]"""
    import zipfile
    import xml.etree.ElementTree as ET
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        ss = []
        if "xl/sharedStrings.xml" in names:
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall(ns + "si"):
                ss.append("".join(t.text or "" for t in si.iter(ns + "t")))
        sheet = "xl/worksheets/sheet1.xml" if "xl/worksheets/sheet1.xml" in names else sorted(n for n in names if n.startswith("xl/worksheets/sheet"))[0]
        rows = []
        for r in ET.fromstring(z.read(sheet)).iter(ns + "row"):
            cells = {}
            for c in r.findall(ns + "c"):
                col = re.match(r"[A-Z]+", c.get("r")).group(0)
                v, t = c.find(ns + "v"), c.get("t")
                if t == "s" and v is not None:
                    cells[col] = ss[int(v.text)]
                elif t == "inlineStr":
                    cells[col] = "".join(x.text or "" for x in c.iter(ns + "t"))
                else:
                    cells[col] = v.text if v is not None else ""
            rows.append(cells)
    return rows


def read_xlsx_sheets(path):
    """كل الشيتات في ملف xlsx: [rows, rows, ...] (rows = قايمة {"A": ..})"""
    import zipfile
    import xml.etree.ElementTree as ET
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    out = []
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        ss = []
        if "xl/sharedStrings.xml" in names:
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall(ns + "si"):
                ss.append("".join(t.text or "" for t in si.iter(ns + "t")))
        sheets = sorted((n for n in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)), key=lambda n: int(re.search(r"(\d+)\.xml", n).group(1)))
        for sh in sheets:
            rows = []
            for r in ET.fromstring(z.read(sh)).iter(ns + "row"):
                cells = {}
                for c in r.findall(ns + "c"):
                    col = re.match(r"[A-Z]+", c.get("r")).group(0)
                    v, t = c.find(ns + "v"), c.get("t")
                    if t == "s" and v is not None:
                        cells[col] = ss[int(v.text)]
                    elif t == "inlineStr":
                        cells[col] = "".join(x.text or "" for x in c.iter(ns + "t"))
                    else:
                        cells[col] = v.text if v is not None else ""
                rows.append(cells)
            out.append(rows)
    return out


FTTS_SHEET_PATTERN = "FTTS_Inservice*.xlsx"       # شيت FTTS in service جنب الكود (عمود Current Hub)
_ftts_hubs = {"map": None}
_SITE_CELL = re.compile(r"[A-Za-z]{0,2}\d{3,5}[A-Za-z]?")


def _norm_site(v):
    v = str(v or "").strip().upper()
    v = re.sub(r"^FTTS[\s_-]*", "", v)
    v = re.sub(r"\.0$", "", v)
    return v.zfill(4) if v.isdigit() and len(v) < 4 else v


def _load_ftts_hubs():
    """site -> اسم الـ Current Hub من شيت FTTS_Inservice*.xlsx (الأحدث). العمود بيتعرف من عنوانه Current Hub، وعمود السايت من عنوانه او من شكل القيم."""
    import glob
    mp = {}
    files = sorted(glob.glob(os.path.join(os.path.dirname(os.path.abspath(__file__)), FTTS_SHEET_PATTERN)), key=os.path.getmtime)
    if files:
        try:
            for rows in read_xlsx_sheets(files[-1]):
                hi = next((i for i, r in enumerate(rows[:15]) if any("current hub" in str(v).lower() for v in r.values())), None)
                if hi is None:
                    continue
                hdr = rows[hi]
                hub_c = next(c for c, v in hdr.items() if "current hub" in str(v).lower())
                site_c = next((c for c, v in hdr.items() if re.fullmatch(r"(ftts\s*)?site(\s*(id|code|name))?", str(v).strip().lower())), None)
                data = rows[hi + 1:]
                if not site_c:
                    cnt = {}
                    for r in data[:300]:
                        for c, v in r.items():
                            if c != hub_c and _SITE_CELL.fullmatch(_norm_site(v)):
                                cnt[c] = cnt.get(c, 0) + 1
                    site_c = max(cnt, key=cnt.get) if cnt else None
                if not site_c:
                    continue
                for r in data:
                    site, hub = _norm_site(r.get(site_c)), str(r.get(hub_c) or "").strip()
                    if site and hub and site not in mp:
                        mp[site] = hub
                break
            print(f"[hub] FTTS in-service sheet: {len(mp)} sites with Current Hub ({os.path.basename(files[-1])})" if mp else
                  f"[hub] {os.path.basename(files[-1])}: no 'Current Hub' column found - hub fallback disabled", flush=True)
        except Exception as ex:
            print(f"[hub] could not read {os.path.basename(files[-1])}: {ex}", flush=True)
    else:
        print(f"[hub] no {FTTS_SHEET_PATTERN} next to the code - hub fallback from the sheet disabled", flush=True)
    _ftts_hubs["map"] = mp


def ftts_current_hub(site):
    if _ftts_hubs["map"] is None:
        _load_ftts_hubs()
    return _ftts_hubs["map"].get(_norm_site(site), "")


def _clean_alias_hub(hint):
    """اسم الهاب من الـ hint اللي في الـ Alias: Khanka-Fiber-000 -> Khanka"""
    toks = [t for t in re.split(r"-", hint or "") if t and not re.fullmatch(r"(fiber|fibre|\d+|poc\d*|to)", t, re.I)]
    return " ".join(toks)


def ftts_hub_fallback(site, text):
    """الهاب مش ظاهر في الـ alarms: اسمه من الـ alarm بتاع الـ FTTS، وإلا من شيت FTTS in service (Current Hub).
    وبعدين في HUB_NAMES_DB: هاب واحد بالاسم ده = كوده واسمه، اكتر من هاب = الاسم بس."""
    name = _clean_alias_hub(_alias_hub_hint(text, site)) or ftts_current_hub(site)
    if not name:
        return ""
    k = _place_key(name)
    codes = [c for c, names in HUB_NAMES_DB.items() if any(_place_key(n) == k for n in names)]
    return hub_label(codes[0], name, text) if len(codes) == 1 else name


def _hub_key(name):
    """مفتاح مطابقة الاسم: من غير اقواس/مسافات/حروف كبيرة، وتشابه (q=k, ou=u, abo=abu)."""
    s = re.sub(r"\(.*?\)", "", name or "").lower()
    s = re.sub(r"[^a-z0-9]", "", s).replace("ou", "u").replace("q", "k")
    return re.sub(r"^abo", "abu", s)


def _load_hub_regions():
    import glob
    keys = {}
    files = sorted(glob.glob(os.path.join(os.path.dirname(os.path.abspath(__file__)), HUB_REGIONS_PATTERN)), key=os.path.getmtime)
    if files:
        try:
            rows = read_xlsx_rows(files[-1])
            hdr = rows[0] if rows else {}
            rc = next((c for c, v in hdr.items() if "region" in v.lower()), "A")
            hc = next((c for c, v in hdr.items() if "hub" in v.lower()), "B")
            cnt = {}
            for r in rows[1:]:
                reg, hub = (r.get(rc) or "").strip(), (r.get(hc) or "").strip()
                if reg and hub:
                    reg = _REGION_CANON.get(reg.lower(), reg)
                    d = cnt.setdefault(_hub_key(hub), {})
                    d[reg] = d.get(reg, 0) + 1
            keys = {k: max(d, key=d.get) for k, d in cnt.items() if k}
            print(f"[flap] TX regions loaded: {len(keys)} hubs from {os.path.basename(files[-1])}", flush=True)
        except Exception as ex:
            print(f"[flap] could not read {os.path.basename(files[-1])}: {ex}", flush=True)
    elif not _hub_reg["warned"]:
        _hub_reg["warned"] = True
        print(f"[flap] no {HUB_REGIONS_PATTERN} next to the code - flap area stays by MTX", flush=True)
    _hub_reg["keys"] = keys


_FLAP_DROP = re.compile(r"^(\d+GE?|LR\d+|POC\d*)$", re.I)


def flap_hub_name(alias):
    """اسم الهاب من الـ Alias: اللي بعد To- / To_ من غير rate و LR و POC. (To-Qous_poc2-POC11_10G-LR1255 -> Qous)"""
    m = re.search(r"(?:^|[^A-Za-z])To[-_ ](.+)$", alias or "")
    if not m:
        return ""
    return "".join(t for t in re.split(r"[-_\s]+", m.group(1)) if t and not _FLAP_DROP.match(t))


def hub_region(hub):
    """TX region للهاب: مطابقة تامة بعد التطبيع، بعدين اسم بيحتوي الاسم ده (safaga ~ Port Safaga)، بعدين تقريبي."""
    if _hub_reg["keys"] is None:
        _load_hub_regions()
    keys = _hub_reg["keys"]
    k = _hub_key(hub)
    if not keys or not k:
        return ""
    if k in keys:
        return keys[k]
    if len(k) >= 5:
        hits = [x for x in keys if k in x]
        if len(hits) == 1:
            return keys[hits[0]]
    best, second, bk = 0.0, 0.0, ""
    for x in keys:
        sc = _similarity(k, x)
        if sc > best:
            best, second, bk = sc, best, x
        elif sc > second:
            second = sc
    if best >= 0.88 and best - second >= 0.04:
        return keys[bk]
    if hub and hub not in _hub_reg["unknown"]:
        _hub_reg["unknown"].add(hub)
        print(f"[flap] hub not in the regions sheet: {hub}", flush=True)
    return ""


TE_LINKS_PATTERN = "ALL_TE_links*.xlsx"          # شيت all TE links (LR/CID + End A + End B = اسم الهاب) جنب الكود، والأحدث هو اللي بيتاخد
_te_links = {"map": None, "warned": False}


def _load_te_links():
    """LR -> قايمة صفوف {rate, a, b} من شيت all TE links (عمود LR/CID وعمود End B = اسم الهاب). نفس الرقم ممكن يتكرر."""
    import glob
    mp = {}
    files = sorted(glob.glob(os.path.join(_HERE, TE_LINKS_PATTERN)), key=os.path.getmtime)
    if files:
        try:
            for rows in read_xlsx_sheets(files[-1]):
                hi = next((i for i, r in enumerate(rows[:15])
                           if any(re.fullmatch(r"lr\s*/\s*cid|lr", str(v).strip().lower()) for v in r.values())
                           and any(str(v).strip().lower() == "end b" for v in r.values())), None)
                if hi is None:
                    continue
                hdr = rows[hi]
                lr_c = next(c for c, v in hdr.items() if re.fullmatch(r"lr\s*/\s*cid|lr", str(v).strip().lower()))
                b_c = next(c for c, v in hdr.items() if str(v).strip().lower() == "end b")
                a_c = next((c for c, v in hdr.items() if str(v).strip().lower() == "end a"), None)
                r_c = next((c for c, v in hdr.items() if str(v).strip().lower().startswith("rate")), None)
                for r in rows[hi + 1:]:
                    m = re.fullmatch(r"\s*(\d+)(?:\.0)?\s*", str(r.get(lr_c) or ""))
                    b = str(r.get(b_c) or "").strip()
                    if m and b:
                        mp.setdefault(int(m.group(1)), []).append(
                            {"rate": str(r.get(r_c) or "").strip() if r_c else "", "a": str(r.get(a_c) or "").strip() if a_c else "", "b": b})
                break
            print(f"[flap] TE links sheet: {len(mp)} LR numbers ({os.path.basename(files[-1])})" if mp else
                  f"[flap] {os.path.basename(files[-1])}: no 'LR/CID' + 'End B' columns found - LR hub lookup disabled", flush=True)
        except Exception as ex:
            print(f"[flap] could not read {os.path.basename(files[-1])}: {ex}", flush=True)
    elif not _te_links["warned"]:
        _te_links["warned"] = True
        print(f"[flap] no {TE_LINKS_PATTERN} next to the code - hub comes from the alarm name only", flush=True)
    _te_links["map"] = mp


def te_link_hub(lr_no, alias_hub="", rate="", line=""):
    """اسم الهاب (End B) للـ LR من شيت all TE links.
    لو الرقم متكرر في الشيت بنقارن كل صف بمعلومات الـ alarm (اسم الهاب في الـ alarm + الـ rate) ونختار الصح.
    لو مش قادرين نحسم بيرجّع "" والكود بيكمل بالاسم اللي في الـ alarm."""
    if _te_links["map"] is None:
        _load_te_links()
    cands = _te_links["map"].get(int(lr_no)) or []
    if not cands:
        return ""
    if len({_hub_key(c["b"]) for c in cands}) == 1:
        return cands[0]["b"]
    kl = _hub_key(line)
    want_rate = re.sub(r"\s", "", rate or "").upper()
    scored = []
    for c in cands:
        kb = _hub_key(c["b"])
        kb2 = re.sub(r"^(el|al)", "", kb)
        name = 0.0
        for k in (kb, kb2):
            if len(k) >= 4 and k in kl:
                name = 1.0
        if alias_hub:
            name = max(name, _similarity(alias_hub, c["b"]))
        rate_ok = bool(want_rate) and re.sub(r"\s", "", c["rate"]).upper() == want_rate
        scored.append((name + (0.15 if rate_ok else 0.0), name, rate_ok, c))
    scored.sort(key=lambda x: -x[0])
    top = scored[0]
    if top[1] >= 0.75 and (len(scored) == 1 or top[0] > scored[1][0]):
        return top[3]["b"]
    by_rate = [x for x in scored if x[2]]                 # مفيش اسم واضح: لو صف واحد بس هو اللي رايته زي الـ alarm
    if len(by_rate) == 1 and by_rate[0][1] >= 0.5:
        return by_rate[0][3]["b"]
    return ""


def flap_area(grp):
    """مكان الفلابنج: TX region (من شيت HUB_Regions) لو متاح، وإلا زي الأول حسب الـ MTX."""
    reg_of = {}
    for e in grp:
        reg_of.setdefault(e["lr"], e.get("region") or "")
    n = len(reg_of)
    cnt = {}
    for r in reg_of.values():
        if r:
            cnt[r] = cnt.get(r, 0) + 1
    if cnt:
        top = max(cnt, key=cnt.get)
        if cnt[top] >= FLAPMON_SAME_MTX_RATIO * n:
            return f"Region: {top}" + ("" if cnt[top] == n else f" ({cnt[top]} of {n})")
        parts = [f"{r} ({c})" for r, c in sorted(cnt.items(), key=lambda kv: -kv[1])]
        if n - sum(cnt.values()):
            parts.append(f"Unknown ({n - sum(cnt.values())})")
        return "Mixed: " + ", ".join(parts)
    return flap_area_mtx(grp)


def flap_area_mtx(grp):
    """(نص المنطقة، ) لو معظم الـ LR تحت نفس الـ MTX بيقول اسمه، وإلا Different area."""
    mtx_of = {}
    for e in grp:
        if e.get("mtx"):
            mtx_of.setdefault(e["lr"], e["mtx"])
    n = len({e["lr"] for e in grp})
    cnt = {}
    for m in mtx_of.values():
        cnt[m] = cnt.get(m, 0) + 1
    if cnt:
        top = max(cnt, key=cnt.get)
        if cnt[top] >= FLAPMON_SAME_MTX_RATIO * n:
            return f"Same MTX: {top} ({cnt[top]} of {n})"
    return "Different area"


_flap_dbg = {}


def flap_debug(rows, events, src):
    """--debug: بيوري اللي الفلابنج شايفه فعلا."""
    ev = sorted(events, key=lambda e: e["when"])
    lrs = {e["lr"] for e in ev}
    log(f"[flap] source={src} | rows={len(rows)} | rows with LR+time={len(ev)} | distinct LRs={len(lrs)} | need > {FLAPMON_MIN_LRS} within {FLAPMON_WINDOW_SECONDS}s")
    if not ev:
        for r in rows[:2]:
            log("[flap]   raw row sample: " + str(r)[:300].replace("\t", " | "))
        return
    log(f"[flap] time range: {ev[0]['when']:%Y-%m-%d %H:%M:%S} -> {ev[-1]['when']:%Y-%m-%d %H:%M:%S}")
    prev = _flap_dbg.get("prev")
    if prev is not None:
        log(f"[flap] since last scan: rows {prev[0]} -> {len(rows)} | newest {prev[1]:%H:%M:%S} -> {ev[-1]['when']:%H:%M:%S}"
            + ("   (NO NEW DATA from the page)" if prev[0] == len(rows) and prev[1] == ev[-1]["when"] else ""))
    _flap_dbg["prev"] = (len(rows), ev[-1]["when"])
    best, best_t, j = 0, ev[0]["when"], 0
    for i in range(len(ev)):
        t0 = ev[i]["when"]
        j = max(j, i)
        while j < len(ev) and (ev[j]["when"] - t0).total_seconds() <= FLAPMON_WINDOW_SECONDS:
            j += 1
        n = len({e["lr"] for e in ev[i:j]})
        if n > best:
            best, best_t = n, t0
    log(f"[flap] biggest group inside the window: {best} LRs (starting {best_t:%H:%M:%S})")
    groups = flap_find_bursts(events, FLAPMON_MIN_LRS - 1)          # كل الجروبات من FLAPMON_MIN_LRS فما فوق (للتأكد بس)
    log(f"[flap] ALL groups with {FLAPMON_MIN_LRS}+ LRs in {FLAPMON_WINDOW_SECONDS}s: {len(groups)}")
    for k, g in enumerate(groups, 1):
        n = len({e["lr"] for e in g})
        log(f"[flap]   #{k}: {min(e['when'] for e in g):%m-%d %H:%M:%S} -> {max(e['when'] for e in g):%H:%M:%S} | {n} LRs"
            + ("" if n > FLAPMON_MIN_LRS else f" | not alerted (alert needs more than {FLAPMON_MIN_LRS})"))
    for e in ev[-8:]:
        log(f"[flap]   {e['when']:%H:%M:%S}  {e['lr']:<8} {e['rate'] or '-':<5} mtx={e['mtx'] or '-'}")


def flap_check(rows, mode=None, use_header=True, src=""):
    events = flap_parse_rows(rows, mode, use_header)
    if DEBUG:
        flap_debug(rows, events, src)
    rate_map = {}
    for e in events:                       # الـ rate بيتاخد من اي نود فيه الـ LR دي
        if e["rate"] and e["lr"] not in rate_map:
            rate_map[e["lr"]] = e["rate"]
    bursts = flap_find_bursts(events)
    if DEBUG:
        log(f"[flap] bursts found (> {FLAPMON_MIN_LRS} LRs in {FLAPMON_WINDOW_SECONDS}s): {len(bursts)}")
    now = datetime.now()
    for grp in bursts:
        key = min(e["when"] for e in grp)
        n = len({e["lr"] for e in grp})
        t1 = max(e["when"] for e in grp)
        age_min = (now - t1).total_seconds() / 60
        st = _flap_pending.get(key)
        if st is None:
            if age_min > FLAPMON_MAX_AGE_MINUTES:                       # قديم (من قبل ما البرنامج يفتح): مايتبعتش
                _flap_pending[key] = {"first": now, "grew": now, "sig": (n, t1), "sent": n}
                if DEBUG:
                    log(f"[flap] burst {n} LRs at {key:%m-%d %H:%M:%S} ({age_min:.0f} min ago): older than FLAPMON_MAX_AGE_MINUTES={FLAPMON_MAX_AGE_MINUTES} - ignored")
                continue
            st = _flap_pending[key] = {"first": now, "grew": min(now, t1), "sig": (n, t1), "sent": 0}
            if DEBUG:
                log(f"[flap] burst {n} LRs at {key:%m-%d %H:%M:%S}: new - waiting {FLAPMON_SETTLE_SECONDS}s to see if it grows")
        elif st["sig"] != (n, t1):
            st["sig"], st["grew"] = (n, t1), now                         # لسه بيزيد: نعيد العدّ
        if st["sent"]:
            if n >= st["sent"] * FLAPMON_REREPORT_RATIO:                 # موجة تانية كبيرة على نفس الفلاب
                st["sent"], st["first"] = 0, now
            else:
                continue
        quiet = (now - st["grew"]).total_seconds()
        waited = (now - st["first"]).total_seconds()
        if quiet < FLAPMON_SETTLE_SECONDS and waited < FLAPMON_MAX_WAIT_SECONDS:
            if DEBUG:
                log(f"[flap] burst {n} LRs at {key:%m-%d %H:%M:%S}: still settling (quiet {quiet:.0f}s of {FLAPMON_SETTLE_SECONDS}s)")
            continue
        st["sent"] = n
        _flap_reported[key] = n
        if DEBUG:
            log(f"[flap] burst {n} LRs at {key:%m-%d %H:%M:%S} ({age_min:.0f} min ago): settled -> alert")
        area = flap_area(grp)
        lrs = sorted({e["lr"] for e in grp}, key=lambda x: int(x[2:]))
        flap_emit(flap_format_report(grp, rate_map, area),
                  {"n": len(lrs), "area": area, "lrs": [(lr, rate_map.get(lr) or "") for lr in lrs],
                   "t0": min(e["when"] for e in grp), "t1": t1})
    for k in [k for k in _flap_pending if (now - k).total_seconds() > 6 * 3600]:     # تنضيف القديم
        del _flap_pending[k]
    return len(events), len(bursts)




# ======================= مراقب الـ LR Flapping (اندمج من nce_flap_monitor) =======================
FLAP_TAB = {"id": None}
_flap_warn = {"n": 0}
_src_last = {}


def src_note(name, src):
    """بيطبع مصدر القراءة (1103 API ولا الشاشة) لما يتغير بس."""
    if _src_last.get(name) != src:
        _src_last[name] = src
        note(f"[source] {name}: {src}")


def _flap_tag():
    m = re.search(r"_t=\d+", FLAPMON_URL)
    tag = m.group(0) if m else ""
    return "" if tag and tag in NCE_URL else tag


def is_flap_tab(t):
    """التاب بتاع الـ flapping (المونيتور الاساسي مبيقراهوش)."""
    tag = _flap_tag()
    return t.get("id") == FLAP_TAB["id"] or (bool(tag) and tag in t.get("url", ""))


def flap_cdp_call(ws_url, method, params=None):
    ws = WebSocketClient(ws_url)
    try:
        ws.send(json.dumps({"id": 1, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(ws.recv())
            if msg.get("id") == 1:
                if "error" in msg:
                    raise RuntimeError(msg["error"].get("message", "CDP error"))
                return msg.get("result", {})
    finally:
        ws.close()


def flap_resolve_tab():
    """بيستخدم تاب الـ flapping لو مفتوح، وإلا بيفتحه في الخلفية في نفس كروم المونيتور."""
    tag = _flap_tag()
    for t in http_json("/json"):
        if t.get("type") == "page" and tag and tag in t.get("url", "") and t.get("webSocketDebuggerUrl"):
            FLAP_TAB["id"] = t["id"]
            return t["id"]
    ws_url = http_json("/json/version")["webSocketDebuggerUrl"]
    tid = flap_cdp_call(ws_url, "Target.createTarget", {"url": FLAPMON_URL, "background": True}).get("targetId")
    FLAP_TAB["id"] = tid    # فورا، عشان المونيتور الاساسي مايقراش التاب ده ابدا
    note("[flap] opened the flapping page in a background tab")
    time.sleep(20)          # استنى الصفحة تحمل
    return tid


_flap_reported = {}
_flap_pending = {}      # بداية الفلاب -> حالته (أول مرة اتشاف / آخر مرة زاد / اتبعت ولا لأ)


flap_history = []        # اخر الفلابنج اللي اتكشف (الاحدث اولا): بيفضل متاح في تاب Flaps حتى لو دوست I saw it
FLAP_HISTORY_MAX = 50


def flap_slack_text(info):
    """رسالة Slack: We have 8 Links flapped at TNT at 14:32  /  ... at different areas at 14:32
    الريجن بيظهر لو نسبة الـ Links فيه >= FLAPMON_SAME_MTX_RATIO (70%)، وإلا different areas."""
    m = re.match(r"(?:Region|Same MTX):\s*(.+?)(?:\s*\(\d+ of \d+\))?$", info.get("area", ""))
    where = m.group(1).strip() if m else "different areas"
    t0 = info.get("t0")
    when = f" at {t0:%H:%M}" if t0 else ""
    return f"We have {info['n']} Links flapped at {where}{when}"


def flap_emit(text, info=None):
    if HAS_CONSOLE:
        print(text, flush=True)
    log(text)
    if info:
        flap_history.insert(0, {"info": info, "at": datetime.now()})
        del flap_history[FLAP_HISTORY_MAX:]
    if FLAPMON_SLACK:
        slack_q.put(flap_slack_text(info) if info else text)        # بيتبعت اوتوماتيك على طول (من غير ما يتأثر بالجرس او سويتش Auto)
    if FLAPMON_POPUP and not ALERTS_ON:
        note("[flap] alert skipped: the bell is muted")
    if FLAPMON_POPUP and ALERTS_ON and info:
        note(f"[flap] ALERT: {info['n']} LRs - {info['area']}")
        if UI_INSTANCE is not None:
            UI_INSTANCE.flap_alerts.put(info)
        else:
            threading.Thread(target=msgbox, args=(text, "NCE LR Flapping", True), daemon=True).start()


def flap_loop():
    if not FLAPMON_ENABLED:
        return
    while True:
        try:
            if not port_open():
                time.sleep(5)
                continue
            tabs = http_json("/json")
            if not any(t.get("id") == FLAP_TAB["id"] for t in tabs):
                with page_lock:
                    was_open = "flap" in page_state and not page_state["flap"]["problem"]
                if FLAP_TAB["id"] is not None and was_open:
                    page_report("flap", "Flapping page", "closed - reopened automatically in the background (check it)")
                FLAP_TAB["id"] = flap_resolve_tab()
                tabs = http_json("/json")
            tab = next((t for t in tabs if t.get("id") == FLAP_TAB["id"]), None)
            if tab and tab.get("webSocketDebuggerUrl"):
                ws_url = tab["webSocketDebuggerUrl"]
                rows = api_rows(ws_url, "occur", skip_cleared=False) if API_READ else None
                if rows is not None:
                    src_note("flapping", "1103 API")
                    flap_check(rows, None, use_header=False, src="API")
                else:
                    _flap_warn["n"] += 1
                    if _flap_warn["n"] % 10 == 1:
                        note(f"[flap] API not ready ({_API_WHY['v'][:160]}) - reading visible rows only")
                    src_note("flapping", f"SCREEN visible rows (API not ready: {_API_WHY['v'][:90]})")
                    rows = cdp_evaluate(ws_url, JS_GET_ROWS) or []      # الصفوف الظاهرة بس
                    flap_check(rows, None, use_header=True, src="page (visible rows)")
                page_tab_result("flap", "Flapping page", True)
        except Exception as e:
            if FLAP_TAB["id"] is not None and port_open():
                page_tab_result("flap", "Flapping page", False)
            if DEBUG:
                log(f"[flap] error: {e}")
        time.sleep(FLAPMON_CHECK_SECONDS)


def debug_key_listener():
    """دوس D في نافذة الـ cmd عشان تشغّل/توقف الـ debug والبرنامج شغال."""
    global DEBUG
    try:
        import msvcrt
    except ImportError:
        return
    while True:
        try:
            if msvcrt.kbhit() and msvcrt.getwch().lower() == "d":
                DEBUG = not DEBUG
                note(f"[debug] {'ON' if DEBUG else 'OFF'}  (press D again to toggle)")
        except Exception:
            pass
        time.sleep(0.2)


# ======================= SSH عن طريق NCE REST API (اندمج من nce_api_ssh) =======================
DEBUG_FILE = os.path.join(_HERE, "ssh_api_debug.txt")
import argparse  # noqa
# بيجرّب بالترتيب (كل حساب بجلسة جديدة، من غير Refresh)
def _read_secrets():
    """بيقرا credentials.json اللي جنب الكود (مش بيترفع على GitHub). لو مش موجود بيرجع فاضي."""
    try:
        with open(os.path.join(_HERE, "credentials.json"), "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        try:
            log("credentials.json غلط:", e)
        except Exception:
            pass
        return {}


_SECRETS = _read_secrets()
SLACK_WEBHOOK_URL = str(_SECRETS.get("slack_webhook_url", "")).strip() or SLACK_WEBHOOK_URL
CREDENTIALS = [(str(c["username"]), str(c["password"])) for c in _SECRETS.get("credentials", [])]  # احتياطي. حساب TACACS بيتحط في الاول من شاشة الدخول (في الذاكرة بس)
COMMAND = "dis int | section i GigabitEthernet | section include ML|Protection|Main|RTN|FTTS|Eband|EBand|EBAND|E-band | i Description|%"      # حالة FTTS
LR_COMMAND = "dis int | section i Last physical up time | section include LR | i Description|%"                  # حالة LR
TYPE_ID = "91226120"            # من الـ capture (بيختلف حسب نوع الجهاز: 89391126 لـ PTN)
COLS, ROWS = 200, 50

RA = "/rest/unitedmgrwebsite/remoteaccess"
PROMPT = re.compile(r"(<[^<>\r\n]{1,80}>|\[[^\[\]\r\n]{1,80}\])\s*$")
YN = re.compile(r"\[Y/N\]\s*:?\s*$", re.I)
AUTH_FAIL = re.compile(r"access denied|authenticat\w*\s*fail|auth\w*\s*fail|incorrect|wrong password|login fail|permission denied|denied", re.I)
ANSI_ERASE = re.compile(r"\x1b\[(\d+)D[ ]*\x1b\[\1D")
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
MORE = "---- More ----"
INSTANCE_RE = re.compile(r"[A-Za-z]+service-\d+-\d+")
WANT_HDR = ("roarand", "x-uni-crsf-token", "x-non-renewal-session", "topostickykey", "xx-backend")


def clean(t):
    t = ANSI.sub("", ANSI_ERASE.sub("", t))
    return t.replace("\r\n", "\n").replace("\r", "\n")


def final_text(t):
    return re.sub(r"[ ]*" + re.escape(MORE) + r"[ ]*", "", clean(t))


# ---------------------------------------------------------------- CDP (الصفحة)
class Page:
    def __init__(self):
        tabs = [t for t in http_json("/json") if t.get("type") == "page" and t.get("webSocketDebuggerUrl")
                and ("Common_Alarm" in t.get("url", "") or "fmAlarm" in t.get("url", ""))]
        if not tabs:
            raise SystemExit("مفيش صفحة NCE (alarms) مفتوحة في كروم (او كروم مش شغال بالـ remote debugging)")
        self.ws, self.n, self.tok, self.title = WebSocketClient(tabs[0]["webSocketDebuggerUrl"], timeout=2), 0, {}, tabs[0].get("title", "")
        self.resp = {}

    def _read(self):
        try:
            return json.loads(self.ws.recv())
        except Exception as e:
            if "time" in str(e).lower() or isinstance(e, TimeoutError):
                return None
            raise

    def _event(self, msg):
        p = msg.get("params", {})
        hs = None
        if msg.get("method") == "Network.requestWillBeSent":
            hs = p.get("request", {}).get("headers")
        elif msg.get("method") == "Network.requestWillBeSentExtraInfo":
            hs = p.get("headers")
        for k, v in (hs or {}).items():
            if k.lower() in WANT_HDR and v:
                self.tok[k.lower()] = v
        if msg.get("method") in ("Network.responseReceived", "Network.responseReceivedExtraInfo"):
            rh = p.get("response", {}).get("headers") if msg["method"].endswith("Received") else p.get("headers")
            for k, v in (rh or {}).items():                   # headers الرد (فيها ممكن اسم الـ backend instance)
                kl = k.lower()
                if kl.startswith("xx-") or "sticky" in kl:
                    self.resp[kl] = str(v)[:200]
                    mm = INSTANCE_RE.search(str(v))
                    if kl == "xx-backend" or (mm and "xx-backend" not in self.tok):
                        self.tok["xx-backend"] = mm.group(0) if mm else str(v)

    def call(self, method, timeout=70, **params):
        self.n += 1
        self.ws.send(json.dumps({"id": self.n, "method": method, "params": params}))
        t0 = time.time()
        while time.time() - t0 < timeout:
            msg = self._read()
            if msg is None:
                continue
            if msg.get("id") == self.n:
                if "error" in msg:
                    raise RuntimeError(msg["error"].get("message", "CDP error"))
                return msg.get("result", {})
            if "method" in msg:
                self._event(msg)
        raise RuntimeError("CDP timeout: " + method)

    def js(self, expr):
        res = self.call("Runtime.evaluate", expression=expr, returnByValue=True)
        if "exceptionDetails" in res:
            raise RuntimeError("js فشل: " + json.dumps(res["exceptionDetails"])[:300])
        return res.get("result", {}).get("value")

    def sniff(self, seconds, need=()):
        end = time.time() + seconds
        while time.time() < end and not all(k in self.tok for k in need):
            msg = self._read()
            if msg and "method" in msg:
                self._event(msg)

    def fetch(self, method, path, headers, body):
        req = {"method": method, "url": path, "headers": headers, "body": body}
        js = ("(async function(r){var o={method:r.method,headers:r.headers,credentials:'include'};"
              "if(r.body!==null)o.body=r.body;var x=await fetch(r.url,o);var h={};x.headers.forEach(function(v,k){h[k]=v;});"
              "return {status:x.status,headers:h,text:await x.text()};})(" + json.dumps(req) + ")")
        res = self.call("Runtime.evaluate", expression=js, returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in res:
            raise RuntimeError("fetch فشل: " + json.dumps(res["exceptionDetails"])[:300])
        return res["result"]["value"]


# ---------------------------------------------------------------- API
def dbg(line):
    try:
        with open(DEBUG_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%H:%M:%S')}] {line}\n")
    except Exception:
        pass                      # لو الفولدر read-only: مايوقفش الـ SSH بسبب ملف الـ debug


class Api:
    def __init__(self, page):
        self.page = page

    def headers(self, path):
        t, h = self.page.tok, {"Content-Type": "application/json;charset=UTF-8", "Accept": "application/json, text/plain, */*"}
        if t.get("roarand"):
            h["roarand"] = t["roarand"]
        if path.startswith(("/rest/emvpndriverservice", "/rest/neresentrywebsite", "/febs")) and t.get("x-uni-crsf-token"):
            h["X-Uni-Crsf-Token"] = t["x-uni-crsf-token"]
        if path.startswith(RA):
            h["topostickykey"] = t.get("topostickykey", "true")
            if t.get("xx-backend"):
                h["XX-Backend"] = t["xx-backend"]
            if "/v2/" in path:
                h["x-non-renewal-session"] = t.get("x-non-renewal-session", "true")
        return h

    def req(self, method, path, body=None, extra=None):
        h = self.headers(path)
        h.update(extra or {})
        r = self.page.fetch(method, path, h, None if body is None else json.dumps(body))
        try:
            j = json.loads(r["text"]) if r["text"].strip().startswith(("{", "[")) else None
        except ValueError:
            j = None
        shown = re.sub(r'("ps"\s*:\s*")[^"]*', r"\1<masked>", json.dumps(body) if body is not None else "")
        if "/v2/" not in path:                                   # الـ poll كتير، مش بنسجّله
            dbg(f"{method} {path} {shown[:200]} -> {r['status']} {r['text'][:300]!r}")
        return r["status"], j, r["text"], r.get("headers", {})

    def learn(self):
        """tokens من طلبات الصفحة نفسها + XX-Backend (زي ما NCE بيعمل في اول طلب i18n)."""
        self.page.call("Network.enable", maxPostDataSize=1000)
        self.page.sniff(25, need=("roarand",))
        if "roarand" not in self.page.tok:
            raise SystemExit("ماشفتش roarand في اي طلب من الصفحة. تأكد ان صفحة NCE مفتوحة وعامل login.")
        self.page.sniff(4, need=("x-uni-crsf-token",))
        if "xx-backend" not in self.page.tok:
            st, _, _, hd = self.req("GET", RA + "/v1/i18n", extra={"XX-Backend-List-Policy": "instanceAndRequest"})
            for k, v in hd.items():
                if k.lower().startswith("xx-") or "sticky" in k.lower():
                    self.page.resp[k.lower()] = str(v)[:200]
                    mm = INSTANCE_RE.search(str(v))
                    if k.lower() == "xx-backend" or (mm and "xx-backend" not in self.page.tok):
                        self.page.tok["xx-backend"] = mm.group(0) if mm else str(v)
            self.page.sniff(1.5)                                  # events بتاعة الرد (فيها headers اكتر من اللي الـ fetch بيشوفها)
            dbg("response headers (xx-*/sticky) of i18n: " + json.dumps(self.page.resp))
        found = sorted(k for k in WANT_HDR if k in self.page.tok)
        print("   tokens/headers اتلقطت:", ", ".join(found))
        if "xx-backend" not in self.page.tok:
            print("   تنبيه: XX-Backend مش معروف (ممكن الـ poll يروح instance غلط). التفاصيل في ssh_api_debug.txt")
        dbg("learned headers: " + ", ".join(found) + " | backend=" + str(self.page.tok.get("xx-backend")))


# الـ poll بيتعمل جوه الصفحة نفسها في loop مستمر (زي NCE بالظبط: دايماً فيه poll شغال)، وبايثون بيقرا اللي وصل بسرعة من غير ما يستنى.
JS_POLLER_START = """/*POLL_START*/
(function (cfg) {
  var old = window.__nce_poll; if (old) old.run = false;
  var st = { sid: cfg.sid, buf: '', run: true, err: null, closed: false, n: 0, done: false };
  window.__nce_poll = st;
  (async function () {
    while (st.run) {
      try {
        var r = await fetch(cfg.url, { method: 'POST', credentials: 'include', headers: cfg.headers, body: JSON.stringify([cfg.sid]) });
        var t = await r.text(); st.n++;
        if (r.status !== 200) { st.err = 'HTTP ' + r.status + ': ' + t.slice(0, 300); break; }
        var j = null; try { j = JSON.parse(t); } catch (e) {}
        var c = j && j.data && j.data[cfg.sid];
        if (c) st.buf += c;
        if (j && j.closeClients && j.closeClients.indexOf(cfg.sid) >= 0) { st.closed = true; break; }
      } catch (e) { st.err = 'fetch: ' + e; break; }
    }
    st.done = true;
  })();
  return true;
})(__CFG__)
"""
JS_POLLER_TAKE = """/*POLL_TAKE*/
(function () {
  var st = window.__nce_poll;
  if (!st) return { err: 'الـ poller مش موجود' };
  var b = st.buf; st.buf = '';
  return { data: b, err: st.err, closed: st.closed, done: st.done, n: st.n };
})()
"""
JS_POLLER_STOP = """/*POLL_STOP*/
(function () { var st = window.__nce_poll; if (st) st.run = false; return true; })()
"""


class Session:
    def __init__(self, api, sid):
        self.api, self.sid, self.seg, self.closed, self.err, self.nchunk, self.more_seen = api, sid, "", False, None, 0, -1
        cfg = {"sid": sid, "url": RA + "/v2/webclient?webClientDomain=ip", "headers": api.headers(RA + "/v2/webclient?webClientDomain=ip")}
        api.page.js(JS_POLLER_START.replace("__CFG__", json.dumps(cfg)))

    def mark(self):
        self.seg, self.more_seen = "", -1

    def stop(self):
        try:
            self.api.page.js(JS_POLLER_STOP)
        except Exception:
            pass

    def poll(self):
        r = self.api.page.js(JS_POLLER_TAKE) or {}
        chunk = r.get("data") or ""
        if r.get("err") and not self.err:
            self.err = r["err"]
            dbg("poller error: " + self.err)
        if r.get("closed"):
            self.closed = True
        if chunk:
            self.nchunk += 1
            if self.nchunk <= 8:
                dbg(f"chunk #{self.nchunk}: {chunk[:200]!r}")
        self.seg += chunk
        return chunk

    def send(self, text):
        st, _, body, hd = self.api.req("PUT", RA + "/v1/webclient", {"id": self.sid, "command": text})
        if st != 200:
            self.err = f"PUT HTTP {st}: {body[:200]}"
            dbg(f"PUT فشل. headers اللي اتبعتت (اسماء بس): {sorted(self.api.headers(RA + '/v1/webclient'))} | response headers: {sorted(hd)}")
            self.stop()
            raise SystemExit(f"الأمر ماتبعتش ({self.err})")

    def send_line(self, text):
        self.send(text)                                           # زي NCE: النص، وبعدين Enter في طلب لوحده
        self.send("\r")

    def wait_state(self, timeout, auth=False):
        """بيستنى: prompt (البرومبت واستقر) | more | yn ([Y/N]) | denied | closed | error | timeout. بيرجّع (state, النص).
        auth=True (وقت الدخول بس): بيدوّر على Access denied و [Y/N]؛ وقت تنفيذ الأمر لأ (الناتج ممكن يحتوي كلمات زيها)."""
        t0 = last = time.time()
        while time.time() - t0 < timeout:
            if self.poll():
                last = time.time()
            txt = clean(self.seg)
            tail = txt.rstrip()
            if self.err:
                return "error", txt
            if self.closed:
                return "closed", txt
            if auth and AUTH_FAIL.search(txt):
                return "denied", txt
            if tail.endswith(MORE) and len(self.seg) > self.more_seen:
                return "more", txt
            if auth and YN.search(tail):
                return "yn", txt
            if PROMPT.search(tail) and time.time() - last > 0.8:
                return "prompt", txt
            time.sleep(0.15)
        return "timeout", clean(self.seg)


class LegacySession(Session):
    """الطريقة القديمة (اللي اشتغلت قبل اضافة LR): poll من بايثون (بيستنى لحد ما السيرفر يرد)، و Enter في نفس طلب الـ PUT،
    وخطوة screen-length قبل الامر. بتتفعّل بـ --legacy."""
    def __init__(self, api, sid):
        self.api, self.sid, self.seg, self.closed, self.err, self.nchunk, self.more_seen = api, sid, "", False, None, 0, -1

    def poll(self):
        st, j, text, _ = self.api.req("POST", RA + "/v2/webclient?webClientDomain=ip", [self.sid])
        chunk = ((j or {}).get("data") or {}).get(self.sid, "") or ""
        if st != 200 and not self.err:
            self.err = f"poll HTTP {st}: {text[:200]}"
        if self.sid in ((j or {}).get("closeClients") or []):
            self.closed = True
        self.nchunk += 1
        if self.nchunk <= 3 or chunk:
            dbg(f"poll #{self.nchunk} HTTP {st}: {text[:300]!r}")
        self.seg += chunk
        return chunk

    def stop(self):
        pass

    def send_line(self, text):
        self.send(text + "\r")


LEGACY = False


def open_session(api, ip, port, user, pwd, title, name, type_id=TYPE_ID):
    body = {"type": "ssh", "host": ip, "port": port, "charset": "UTF-8", "webClientDomain": "ip", "title": title,
            "typeId": type_id, "isDefaultBackSpace": True, "defaultScrollLine": 50000, "showPort": True,
            "userName": user, "tabId": str(uuid.uuid4()), "ps": "", "cols": COLS, "rows": ROWS, "isPrivateKeyAuth": False}
    if name:
        body["neName"] = name
    st, j, text, _ = api.req("POST", RA + "/v1/webclient", body)             # 1) تسجيل الجلسة (+ fingerprint)
    if not j or j.get("returnCode") != "10000" or not j.get("id"):
        return None, f"فتح الجلسة فشل (HTTP {st}): {text[:200]}"
    # 2) نفس الـ body + الباسورد + sshId (id اول رد) + isAuthRequest  (ده اللي NCE بيبعته بالظبط حسب nce_capture_1.txt)
    body.update({"ps": pwd, "sshId": j["id"], "isAuthRequest": True, "isTrustRequest": False})
    st, j2, text, _ = api.req("POST", RA + "/v1/webclient", body)
    if not j2 or j2.get("returnCode") != "10000":
        return None, f"ارسال الباسورد فشل (HTTP {st}): {text[:200]}"
    if j2.get("id") != j["id"]:
        dbg(f"تنبيه: الرد التاني رجّع id مختلف ({j['id']} -> {j2.get('id')})")
    return (LegacySession if LEGACY else Session)(api, j2.get("id") or j["id"]), ""


def login(api, ip, port, title, name, type_id=TYPE_ID):
    why = "مفيش حسابات"
    for user, pwd in CREDENTIALS:
        if not SSH_ENABLED["v"]:
            raise SystemExit("SSH switched off")
        print(f"2) بفتح جلسة بحساب {user}")
        sess, why = open_session(api, ip, port, user, pwd, title, name, type_id)
        if not sess:
            print("   ", why)
            continue
        for _ in range(4):
            state, txt = sess.wait_state(SSH_LOGIN_WAIT, auth=True)
            if state == "yn":                                     # "Change now? [Y/N]" بتاعة الباسورد الابتدائي
                sess.send("n")                                    # زي NCE بالظبط: حرف n وبعدين Enter
                sess.send("\r")
                sess.mark()
                continue
            if state == "prompt":
                print(f"3) logged in: {PROMPT.search(txt.rstrip()).group(0)} ({user})")
                return sess, user
            why = f"{user}: {state}: {sess.err or ' | '.join(x.strip() for x in txt.strip().splitlines()[-2:])}"
            break
        sess.stop()
        print("    فشل:", why)
        dbg("login failed: " + why)
    raise SystemExit("تسجيل الدخول فشل بكل الحسابات. آخر سبب: " + why)


def run_command(sess, cmd, timeout=None):
    if not SSH_ENABLED["v"]:
        raise SystemExit("SSH switched off")
    timeout = timeout or SSH_CMD_TIMEOUT
    sess.mark()
    sess.send_line(cmd)
    t_start = time.time()
    end = t_start + timeout
    while time.time() < end:
        if not SSH_ENABLED["v"]:
            raise SystemExit("SSH switched off")         # get_utilization هيقفل الجلسة بـ quit ويتأكد
        state, txt = sess.wait_state(30)
        if state == "more":
            sess.more_seen = len(sess.seg)                        # ماتبعتش مسافة تانية قبل ما يوصل كلام جديد
            sess.send(" ")
            continue
        if state in ("closed", "error"):
            sess.stop()
            raise SystemExit(f"الجلسة وقفت اثناء تنفيذ الامر ({state}): {sess.err or ''}")
        if state == "prompt":
            break
        if state == "timeout":                                # النود لسه مارجّعش البرومبت: نكمّل نستنى لحد الـ timeout الكلي (مش نخرج بعد 30 ثانية)
            print(f"   (النود لسه بيرد... {int(time.time() - t_start)}s من {timeout}s)")
    out = final_text(sess.seg).split("\n")
    if out and out[0].strip() and cmd[:20] in out[0]:             # سطر الـ echo بتاع الأمر
        out = out[1:]
    while out and (not out[-1].strip() or PROMPT.match(out[-1].strip())):
        out.pop()
    return [l.rstrip() for l in out]


# ---------------------------------------------------------------- حساب الـ utilization
DESC_RE = re.compile(r"^\s*Description\s*:\s*(.*?)\s*$", re.I)
RATE_RE = re.compile(r"(input|output)\s+utility\s+rate\s*:\s*([\d.]+)\s*%", re.I)
TIER1_RE = re.compile(r"main|protection|ftts", re.I)
TIER2_RE = re.compile(r"(?<![A-Za-z])ML(?![a-z])|rtn", re.I)
TIER3_RE = re.compile(r"e[-_ ]?band", re.I)           # لو مفيش ولا Main/Protection/FTTS ولا ML/RTN: بورت الـ Eband
IGNORE_UP_TO = 0.01                 # أي بورت قيمته 0 او 0.01 مابنخدوش (في الاول: Main/Protection/FTTS)


def parse_ports(lines):
    """لكل Description بيجمع input و output، وقيمة البورت = الاكبر فيهم."""
    ports, cur = [], None
    for l in lines:
        m = DESC_RE.match(l)
        if m:
            cur = {"desc": m.group(1), "in": None, "out": None}
            ports.append(cur)
            continue
        r = RATE_RE.search(l)
        if r and cur is not None:
            cur["in" if r.group(1).lower() == "input" else "out"] = float(r.group(2))
    ports = [p for p in ports if p["in"] is not None or p["out"] is not None]
    for p in ports:
        p["val"] = max(v for v in (p["in"], p["out"]) if v is not None)
    return ports


def calc_utilization(lines):
    """الترتيب:
    1) Main / Protection / FTTS (ومعاهم اي بورت قيمته اكبر من 0.01): بنختار الاكبر بينهم.
    2) لو مفيش ولا واحد منهم (او كلهم 0 / 0.01): بنختار الاكبر بين بورتات ML / RTN.
    3) لو مفيش ولا حاجة من اللي فوق: بنختار الاكبر بين بورتات Eband.
    بيرجّع (القيمة او None, البورت اللي اتختار, كل البورتات)."""
    ports = parse_ports(lines)
    tier1 = [p for p in ports if TIER1_RE.search(p["desc"]) and p["val"] > IGNORE_UP_TO]
    if tier1:
        return max(tier1, key=lambda p: p["val"])["val"], max(tier1, key=lambda p: p["val"]), ports
    tier2 = [p for p in ports if TIER2_RE.search(p["desc"])]
    if tier2:
        best = max(tier2, key=lambda p: p["val"])
        return best["val"], best, ports
    tier3 = [p for p in ports if TIER3_RE.search(p["desc"])]
    if tier3:
        best = max(tier3, key=lambda p: p["val"])
        return best["val"], best, ports
    return None, None, ports


RATE_G_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*G(?![A-Za-z])", re.I)          # "10G_To_MOK..." -> 10
DIR_RE = re.compile(r"(?<![A-Za-z])to[_\-\s]+([A-Za-z0-9]+)", re.I)               # "To_MOK" -> MOK


def lr_info(p):
    m, d = RATE_G_RE.match(p["desc"]), DIR_RE.search(p["desc"])
    p["rate"], p["dir"] = (float(m.group(1)) if m else None), (d.group(1).upper() if d else None)
    return p


def calc_lr_utilization(lines, lr_no):
    """حالة LR واقعة: بنجيب الريت (10G/1G) والدايركشن (To_XXX) بتوعها، وبنختار بورت بديل (من غير FTTS، وقيمته اكبر من 0.01) بالترتيب:
    1) نفس الريت ونفس الدايركشن  2) ريت مختلف ونفس الدايركشن  3) نفس الريت ودايركشن مختلف  4) ريت مختلف ودايركشن مختلف.
    جوه كل مرحلة بنختار الاكبر. بيرجّع (القيمة, البورت, كل البورتات, معلومة عن الاختيار, البورتات الواقعة)."""
    ports = [lr_info(p) for p in parse_ports(lines)]
    pat = re.compile(r"(?<![A-Za-z0-9])LR[_\-\s]?" + re.escape(lr_no) + r"(?!\d)", re.I)
    down = [p for p in ports if pat.search(p["desc"])]
    if not down:
        return None, None, ports, f"مالقيتش LR{lr_no} في الناتج", []
    d = down[0]
    same = lambda x, y: x is not None and x == y
    cands = [p for p in ports if p not in down and "ftts" not in p["desc"].lower() and p["val"] > IGNORE_UP_TO]
    tiers = [("نفس الريت ونفس الدايركشن", lambda p: same(p["rate"], d["rate"]) and same(p["dir"], d["dir"])),
             ("ريت مختلف ونفس الدايركشن", lambda p: not same(p["rate"], d["rate"]) and same(p["dir"], d["dir"])),
             ("نفس الريت ودايركشن مختلف", lambda p: same(p["rate"], d["rate"]) and not same(p["dir"], d["dir"])),
             ("ريت مختلف ودايركشن مختلف", lambda p: not same(p["rate"], d["rate"]) and not same(p["dir"], d["dir"]))]
    head = f"LR{lr_no}: rate={d['rate']:g}G" if d["rate"] is not None else f"LR{lr_no}: rate=?"
    head += f" direction={d['dir']}"
    for label, test in tiers:
        hit = [p for p in cands if test(p)]
        if hit:
            best = max(hit, key=lambda p: p["val"])
            return best["val"], best, ports, f"{head} -> اتاخد من: {label}", down
    return None, None, ports, f"{head} -> مفيش بورت بديل قيمته اكبر من {IGNORE_UP_TO} (من غير FTTS)", down


def utilization_report(lines, kind="FTTS", lr_no=None):
    f = lambda v: "-" if v is None else f"{v:.2f}%"
    if kind == "LR":
        val, best, ports, info, down = calc_lr_utilization(lines, lr_no)
        rows = [f"{'>>' if p is best else ('XX' if p in down else '  ')} {p['desc'][:40]:40} {(str(int(p['rate'])) + 'G') if p['rate'] else '?':>4} {p['dir'] or '?':>5}"
                f"  in {f(p['in']):>7}  out {f(p['out']):>7}  max {p['val']:.2f}%" for p in ports]
        last = f"Utilization = {val:.2f}%" if val is not None else "Utilization = مفيش بيانات"
        return "\n".join(rows + ["", info, last]), val
    val, best, ports = calc_utilization(lines)
    rows = [f"{'>>' if p is best else '  '} {p['desc'][:42]:42} in {f(p['in']):>7}  out {f(p['out']):>7}  max {p['val']:.2f}%" for p in ports]
    last = f"Utilization = {val:.2f}%" if val is not None else "Utilization = مفيش بيانات (مفيش بورتات Main/Protection/FTTS/ML/RTN في الناتج)"
    return "\n".join(rows + ["", last]), val


IP_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")


def valid_ip(ip):
    return bool(IP_RE.match(ip)) and all(int(x) <= 255 for x in ip.split("."))


def parse_kind(text):
    """'' / 'FTTS' / 'LR275' / 'LR 275' -> (kind, lr_no)"""
    t = (text or "").strip()
    if not t or re.match(r"ftts", t, re.I):
        return "FTTS", None
    m = re.match(r"^LR[\s_\-]*(\d+)$", t, re.I)
    if m:
        return "LR", m.group(1)
    raise ValueError("اكتب FTTS او LR مع رقمها كامل (مثال: LR275)")


def calc_up_utilization(lines, lr_no=None):
    """بعد ما اللينك قام: الامر على الهاب بيرجّع بورتات اللينك ده بس -> الاكبر بين in/out (من غير فلتر 0.01)."""
    ports = parse_ports(lines)
    if lr_no:
        pat = re.compile(r"(?<![A-Za-z0-9])LR[_\-\s]?" + re.escape(lr_no) + r"(?!\d)", re.I)
        ports = [p for p in ports if pat.search(p["desc"])] or ports
    best = max(ports, key=lambda p: p["val"]) if ports else None
    return (best["val"] if best else None), best, ports, "UP: الاكبر بين in/out للبورتات اللي رجعت من الهاب"


_UTIL = {"api": None}


def close_session(sess, wait=15):
    """quit ثم استنى تأكيد NCE ان الجلسة (الترمنال) اتقفلت (closeClients). لو ماتأكدش بيجرب exit مرة تانية. بيرجّع True لو اتأكد."""
    for attempt, cmd in enumerate(("quit", "exit")):
        try:
            sess.send_line(cmd)
            end = time.time() + wait
            while time.time() < end and not (sess.closed or sess.err):
                sess.poll()
                time.sleep(0.3)
        except BaseException:
            pass
        if sess.closed:
            break
        if attempt == 0:
            print("   تنبيه: قفل الجلسة ماتأكدش، بحاول تاني (exit)")
    try:
        sess.stop()
    except BaseException:
        pass
    return bool(sess.closed)


MTX_ALIAS = {"MOK": "MKT", "MKT": "MOK", "ZHR": "CA4", "CA4": "ZHR", "CA5": "CAI5", "CAI5": "CA5"}      # نفس الـ MTX باسمين


def _ssh_run(ip, work):
    """جلسة واحدة: login -> work(run) -> quit مع تأكيد القفل. بيرجّع ناتج work او None لو فشل."""
    sess = None
    try:
        if _UTIL["api"] is None:
            api = Api(Page())
            api.learn()
            api.page.call("Network.disable")
            _UTIL["api"] = api
        sess, _ = login(_UTIL["api"], ip, "22", f"SSH {ip}", "")
        if not SSH_ENABLED["v"]:
            raise SystemExit("SSH switched off")
        return work(lambda cmd: run_command(sess, cmd))
    except BaseException as e:
        dbg(f"ssh_run {ip} failed: {e!r}")
        if not isinstance(e, SystemExit) or "HTTP 4" in str(e):
            _UTIL["api"] = None
        return None
    finally:
        if sess is not None:
            ok = close_session(sess)
            print("   الجلسة اتقفلت (NCE أكد)" if ok else "   تنبيه: قفل الجلسة ماتأكدش")


def parse_tunnels(txt):
    rows = []
    if isinstance(txt, (list, tuple)):
        txt = "\n".join(txt)
    for l in (txt or "").splitlines():
        m = re.match(r"\s*(Tun\S+)\s+(\S+)\s+(\S+)\s+(.*)", l)
        if m:
            rows.append((m.group(1), m.group(2).lower(), m.group(3).lower(), m.group(4).strip()))
    return rows


def parse_bfd(txt):
    rows = []
    if isinstance(txt, (list, tuple)):
        txt = "\n".join(txt)
    for l in (txt or "").splitlines():
        m = re.match(r"\s*(\d+)\s+(\d+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)", l)
        if m:
            rows.append((m.group(3), m.group(4), m.group(6)))      # (peer ip, state, interface)
    return rows


def lr_up_check(ip, lr_no, mtxs, port):
    """بعد ما LR يقوم، على الهاب: (1) كل التونلز ناحية الـ MTX (PHY و Protocol) up  (2) كل BFD sessions على بورت الـ LR State=Up.
    بيرجّع {"ok": bool, "note": "tunnel down" / "bfd down" / ...} او None لو الفحص ماتمش."""
    def work(run_raw):
        def run(cmd):                       # run_command بيرجّع list من السطور، والـ parsers محتاجة نص
            r = run_raw(cmd)
            return "\n".join(r) if isinstance(r, (list, tuple)) else str(r or "")
        bad = []
        for mtx in (mtxs or []):
            for nm in [mtx] + ([MTX_ALIAS[mtx]] if mtx in MTX_ALIAS else []):         # لو الاسم الاول ملقاش تونلز نجرب التاني
                cmd = f"dis int des | i Tun | i {nm} | i L3VPN"
                print("   فحص التونلز:", cmd)
                rows = parse_tunnels(run(cmd))
                if rows:
                    for r in rows:
                        print(f"     {r[0]}  PHY {r[1]}  Protocol {r[2]}  {r[3][:40]}")
                    if any(r[1] != "up" or r[2] != "up" for r in rows):
                        bad.append("tunnel down")
                    break
                print("     (مفيش تونلز بالاسم ده)")
        pn = re.search(r"\d+/\d+/\d+", port or "")
        if not pn:                                                                   # البورت مش محفوظ: نلاقيه من وصف الـ LR على الهاب
            out = run(f"dis int des | i LR{lr_no}")
            pm = re.search(r"GE(\d+/\d+/\d+)", out) or re.search(r"(\d+/\d+/\d+)", out)
            pn = pm if pm else None
        if pn:
            num = pn.group(1) if pn.groups() else pn.group(0)
            cmd = f"display bfd session all | i {num}"
            print("   فحص BFD:", cmd)
            rows = parse_bfd(run(cmd))
            for r in rows:
                print(f"     peer {r[0]}  State {r[1]}  {r[2]}")
            if any(r[1].lower() != "up" for r in rows):
                bad.append("bfd down")
        return {"ok": not bad, "note": " + ".join(dict.fromkeys(bad))}
    return _ssh_run(ip, work)


def get_utilization(ip, kind, lr_no=None, mode="down", site=None):
    """للدمج مع nce_alarm_monitor: جلسة واحدة (فتح -> امر -> quit -> تأكيد القفل) ومحاولة واحدة بس. بيرجّع القيمة او None."""
    sess = None
    try:
        if _UTIL["api"] is None:
            api = Api(Page())
            api.learn()
            api.page.call("Network.disable")                        # الـ tokens اتلقطت، مش عايزين events تتراكم
            _UTIL["api"] = api
        api = _UTIL["api"]
        sess, _ = login(api, ip, "22", f"SSH {ip}", "")
        if not SSH_ENABLED["v"]:
            raise SystemExit("SSH switched off")
        if mode == "up":                                            # بعد القيام: الامر على الهاب (اللينك ده بس)
            cmd = (f"dis int | section i LR{lr_no} | section i Last physical | i Description|%" if kind == "LR"
                   else f"dis int | section i FTTS | section i {site} | section i Last physical | i Description|%")
            print(f"   (UP: {ip})  {cmd}")
            out = run_command(sess, cmd)
            res = calc_up_utilization(out, lr_no if kind == "LR" else None)
            for p_ in res[2]:
                print(f"   - {p_['desc']}  (in {p_['in']}%  out {p_['out']}%)")
        else:
            out = run_command(sess, LR_COMMAND if kind == "LR" else COMMAND)
            res = calc_lr_utilization(out, lr_no) if kind == "LR" else calc_utilization(out)
        dbg(f"util {ip} {kind}{lr_no or ''}: {res[0]}")
        best = res[1]
        print("4) الأمر خلص، Utilization =", res[0])
        if best:
            print(f"   البورت: {best['desc']}  (in {best['in']}%  out {best['out']}%)")
        if len(res) > 3:
            print("  ", res[3])
        else:
            print("   (لو مفيش Main/Protection/FTTS اتاخد من ML/RTN، ولو مفيش فيهم اتاخد من Eband)")
        return res[0]
    except BaseException as e:
        dbg(f"util {ip} {kind}{lr_no or ''} failed: {e!r}")
        if not isinstance(e, SystemExit) or "HTTP 4" in str(e):
            _UTIL["api"] = None                                     # tokens/اتصال قديم: يتعلموا من جديد المرة الجاية
        return None
    finally:
        if sess is not None:
            ok = close_session(sess)
            print("   الجلسة اتقفلت (NCE أكد)" if ok else "   تنبيه: قفل الجلسة ماتأكدش")
            dbg(f"util {ip}: session close {'confirmed' if ok else 'NOT confirmed'}")



def ask_tacacs(parent=None):      # parent = نافذة البرنامج: بتتفتح فوقها لما SSH يتفتح من جوه (من غيره = شاشة البداية)
    """شاشة دخول بتطلب حساب TACACS (للـ SSH بتاع الـ Utilization). بيتحفظ في الذاكرة بس. بيرجّع (user, pwd) او None لو قفلتها."""
    try:
        import tkinter as tk
    except Exception:
        import getpass
        u = input("TACACS username: ").strip()
        return (u, getpass.getpass("TACACS password: ")) if u else None
    BG, CARD, CY, RED, TXT, DIM = "#07080F", "#0D1120", "#00BCD4", "#FF5C7C", "#E6ECF5", "#8A96AB"
    r = tk.Toplevel(parent) if parent is not None else tk.Tk()
    r.title("NCE Watch - Login")
    r.configure(bg=CY)
    r.resizable(False, False)
    r.attributes("-topmost", True)
    W, H = 380, 360
    r.geometry(f"{W}x{H}+{(r.winfo_screenwidth() - W) // 2}+{(r.winfo_screenheight() - H) // 2}")
    box = tk.Frame(r, bg=BG)
    box.pack(fill="both", expand=True, padx=2, pady=2)
    tk.Label(box, text="NCE WATCH", bg=BG, fg=CY, font=("Segoe UI", 18, "bold")).pack(pady=(22, 0))
    tk.Label(box, text="Enter your TACACS account to turn SSH on" if parent is not None else "TACACS account (SSH utilization)",
             bg=BG, fg=DIM, font=("Segoe UI", 9)).pack(pady=(0, 14))
    res = {"v": None}

    def field(label, show=None):
        tk.Label(box, text=label, bg=BG, fg=DIM, font=("Segoe UI", 9, "bold"), anchor="w").pack(fill="x", padx=36)
        e = tk.Entry(box, show=show, bg=CARD, fg=TXT, insertbackground=TXT, relief="flat", font=("Segoe UI", 11),
                     highlightthickness=1, highlightbackground="#26324A", highlightcolor=CY)
        e.pack(fill="x", padx=36, pady=(2, 10), ipady=5)
        return e

    eu, ep = field("Username"), field("Password", "\u2022")
    msg = tk.Label(box, text="", bg=BG, fg=RED, font=("Segoe UI", 9))
    msg.pack()

    def go(_e=None):
        u, p = eu.get().strip(), ep.get()
        if not u or not p:
            msg.config(text="Enter username and password")
            return
        res["v"] = (u, p)
        r.destroy()

    btn = tk.Label(box, text="TURN SSH ON" if parent is not None else "START", bg=CY, fg=BG, font=("Segoe UI", 11, "bold"), cursor="hand2", pady=7)
    btn.pack(fill="x", padx=36, pady=(8, 0))
    btn.bind("<Button-1>", go)

    def skip(_e=None):
        res["v"] = "skip"
        r.destroy()

    sk = tk.Label(box, text="Cancel  (keep SSH off)" if parent is not None else "Skip  (SSH off)", bg=BG, fg=DIM, font=("Segoe UI", 9), cursor="hand2")
    sk.pack(pady=(10, 0))
    sk.bind("<Button-1>", skip)
    for w in (eu, ep, r):
        w.bind("<Return>", go)
    r.bind("<Escape>", lambda e: r.destroy())
    eu.focus_force()
    if parent is not None:
        try:
            r.grab_set()
        except Exception:
            pass
        parent.wait_window(r)
    else:
        r.mainloop()
    return res["v"]


def ssh_enable_request(parent=None):
    """SSH بيتفتح من السويتش: لو اتعمل Skip في الأول ومفيش حساب TACACS، بيطلب اليوزر والباسورد.
    بيرجّع True لو SSH ينفع يشتغل، و False لو الشخص لغى (والسويتش بيفضل OFF)."""
    if TACACS_SET["v"]:
        return True
    try:
        cred = ask_tacacs(parent)
    except Exception as e:
        note(f"[ssh] could not open the login window: {e}")
        return False
    if not cred or cred == "skip":
        return False
    CREDENTIALS[:] = [c for c in CREDENTIALS if c[0] != cred[0]]
    CREDENTIALS.insert(0, cred)                 # في الذاكرة بس
    TACACS_SET["v"] = True
    return True


def main():
    global UI_INSTANCE
    try:
        import tkinter  # noqa: F401
        have_tk = True
    except Exception:
        have_tk = False
        log("WARNING: tkinter is not installed - side box disabled (basic popup only).")
        log("Fix: reinstall Python and tick 'tcl/tk and IDLE' in Optional Features.")

    if "--test" in sys.argv:   # معاينة الشكل بدون كروم
        if not have_tk:
            log("tkinter is required for --test")
            return
        now = datetime.now()
        with state_lock:
            entries["FTTS 4197"] = {"state": "red", "since": now - timedelta(minutes=8),
                                    "absent_since": None, "alerted": True}
            entries["LR356"] = {"state": "orange", "since": now - timedelta(minutes=9),
                                "absent_since": now - timedelta(minutes=1), "alerted": True}
            done["FTTS A6731"] = {"since": now - timedelta(minutes=20), "recovered_at": now,
                                  "down_secs": 14 * 60}
            for i in range(8):          # صفوف زيادة عشان تجرب السكرول
                entries[f"LR{400 + i}"] = {"state": "red", "since": now - timedelta(minutes=6 + i),
                                           "absent_since": None, "alerted": True}
        UI_INSTANCE = UI()
        UI_INSTANCE.alerts.put([(8.0, "FTTS 4197", now - timedelta(minutes=8)),
                                (5.0, "LR356", now - timedelta(minutes=5))]
                               + [(6.0 + i, f"LR{400 + i}", now - timedelta(minutes=6 + i)) for i in range(5)])
        UI_INSTANCE.run()
        return

    if "--replay" not in sys.argv:
        cred = ask_tacacs()
        if not cred:
            print("No TACACS account entered - exiting.")
            return
        if cred == "skip":
            SSH_ENABLED["v"] = False
        else:
            CREDENTIALS.insert(0, cred)
            TACACS_SET["v"] = True
    ftts_current_hub("0")                 # تحميل شيتات HUB_Regions / FTTS_Inservice دلوقتي عشان رسايلهم تظهر اول ما الكود يشتغل
    hub_region("x")
    threading.Thread(target=slack_worker, daemon=True).start()
    threading.Thread(target=util_worker, daemon=True).start()

    if "--replay" in sys.argv:   # يشغّل الكود على صفوف مكتوبة في ملف نصي ويطبع الريبورتات (مبيبعتش على Slack الا لو زودت --send)
        global SLACK_ENABLED
        if "--send" not in sys.argv:
            SLACK_ENABLED = False
        idx = sys.argv.index("--replay")
        path = sys.argv[idx + 1] if idx + 1 < len(sys.argv) else "test_rows.txt"
        with open(path, encoding="utf-8") as f:
            rows = [ln.rstrip("\n") for ln in f if ln.strip()]
        t0 = datetime.now().replace(microsecond=0) - timedelta(minutes=6)
        steps = [
            ("first seen", t0, rows),
            ("5 min later -> RED", t0 + timedelta(minutes=5, seconds=5), rows),
            ("gone from view -> ORANGE", t0 + timedelta(minutes=6), []),
            ("5 min absent -> GREEN (UP)", t0 + timedelta(minutes=11, seconds=5), []),
        ]
        for name, when, rws in steps:
            times = {}
            sides = {}
            links = {}
            lrinfo = {}
            alarms = parse_alarms(rws, times, sides, links, lrinfo)
            current_lines.clear()
            current_lines.update(alarms)
            current_times.clear()
            current_times.update(times)
            current_sides.clear()
            current_sides.update(sides)
            current_links.clear()
            current_links.update(links)
            current_lr.clear()
            current_lr.update(lrinfo)
            update_site_hub(rws)
            update_site_mtx(rws)
            update_entries(set(alarms), when)
            with state_lock:
                st = {l: e["state"] for l, e in entries.items()}
                st.update({l: "green" for l in done})
            log(f"[replay] {name}: {st}")
        time.sleep(4)
        log("[replay] finished. Reports above are what would be sent to Slack" + (" (sent)." if "--send" in sys.argv else " (not sent: add --send to really send)."))
        return

    if "--slack-test" in sys.argv:   # يبعت ريبورت تجريبي على Slack بدون ما يستنى alarm حقيقي
        if not SLACK_WEBHOOK_URL.startswith("https://hooks.slack.com/"):
            log("[Slack] SLACK_WEBHOOK_URL is empty or not a hooks.slack.com URL. Current value: "
                f"{SLACK_WEBHOOK_URL[:40]!r}")
        sample = datetime.now() - timedelta(minutes=7)
        line = "Link Down | x | Alias=FTTS_A6731-AboKeer_to_POC3_A6731 If Memo=--"
        slack_q.put(build_report("down", "FTTS A6731", sample, None, line))
        slack_q.put(build_report("up", "FTTS A6731", sample, datetime.now(), line))
        time.sleep(8)
        log("Slack test finished. Check the output above.")
        return

    if "--api-dump" in sys.argv:
        connect()
        api_dump()
        if HAS_CONSOLE:
            input("Press Enter to close...")
        return

    if "--heap-dump" in sys.argv:
        idx = sys.argv.index("--heap-dump")
        connect()
        heap_dump(sys.argv[idx + 1] if idx + 1 < len(sys.argv) else "LR")
        if HAS_CONSOLE:
            input("Press Enter to close...")
        return

    if not acquire_single_instance():
        msgbox("NCE Watch is already running.\nLook for the small box on the edge of the screen.")
        return

    note("Starting...")
    connect()
    note("Connected. Monitoring is running.")
    threading.Thread(target=flap_loop, daemon=True).start()
    if HAS_CONSOLE:
        threading.Thread(target=debug_key_listener, daemon=True).start()

    if have_tk:
        UI_INSTANCE = UI()
        threading.Thread(target=monitor_loop, daemon=True).start()
        UI_INSTANCE.run()
    else:
        msgbox("tkinter is not installed, so the side box is disabled.\nYou will only get alert messages.", error=True)
        monitor_loop()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("Error:", e)
        log_exc()
        if HAS_CONSOLE:
            input("Press Enter to close...")
        else:
            msgbox(f"NCE Watch stopped because of an error:\n\n{e}", error=True)
