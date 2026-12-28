#!/usr/bin/env python3
"""Palm Desk for macOS: view and edit Palm PIM data through jichu4n/palm-sync."""
import base64, csv, datetime as dt, json, os, platform, queue, shutil, signal, struct, subprocess, sys
import tempfile, threading
import tkinter as tk
from pathlib import Path
from tkinter import ttk, filedialog, messagebox, scrolledtext
import hashlib, hmac, secrets

# Apple's /usr/bin/python3 ships Tk 8.5, which misdraws windows: restart with Homebrew's Python.
if sys.platform == "darwin" and tk.TkVersion < 8.6:
    for brew_py in ("/opt/homebrew/opt/python@3.13/bin/python3.13",
                    "/usr/local/opt/python@3.13/bin/python3.13"):
        if Path(brew_py).exists() and subprocess.run([brew_py, "-c", "import tkinter"]).returncode == 0:
            os.execv(brew_py, [brew_py, os.path.abspath(__file__), *sys.argv[1:]])
    sys.exit("This Python has an old Tk. Run:  bash setup_mac.sh\n"
             "(it installs python@3.13 and python-tk@3.13 with Homebrew)")

PS_DIR = Path(os.environ.get("PALM_SYNC_DIR", Path.home() / ".local/share/palm-sync"))
CLI = PS_DIR / "dist/bin/cli.js"
DATA = Path.home() / "PalmSync"
ENC = "cp1252"
SECRET = 0x10

# ---------- application password (only a salted hash is stored) ----------
def password_file(): return DATA / "password.json"

def read_password():
    """None = never asked, {} = switched off, otherwise salt and hash."""
    f = password_file()
    return json.loads(f.read_text()) if f.exists() else None

def hash_password(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 600_000).hex()

def write_password(password):
    record = {}
    if password:
        salt = secrets.token_hex(16)
        record = {"salt": salt, "hash": hash_password(password, salt)}
    DATA.mkdir(parents=True, exist_ok=True)
    password_file().write_text(json.dumps(record))
    password_file().chmod(0o600)

def palm_hash(password):
    """Palm OS 4 and later report the password as an MD5 digest."""
    return hashlib.md5(password.encode(ENC, "replace")).hexdigest()

def password_ok(password):
    r = read_password()
    if "palm" in r:
        return hmac.compare_digest(r["palm"], palm_hash(password))
    return hmac.compare_digest(r["hash"], hash_password(password, r["salt"]))
TESTED_COMMIT = "f4da46b8fc400c611fddba2cb4be5c236d03e2f2"   # palm-sync, as in the setup script

def palm_sync_commit():
    """Installed palm-sync commit, read from its .git folder (no network, no git call)."""
    try:
        git = PS_DIR / ".git"
        head = (git / "HEAD").read_text().strip()
        if head.startswith("ref: "):
            head = (git / head[5:]).read_text().strip()
        return head
    except OSError:
        return ""

def version_problems():
    problems = []
    commit = palm_sync_commit()
    if not CLI.exists():
        problems.append(f"palm-sync is not installed or not built in {PS_DIR}")
    elif commit != TESTED_COMMIT:
        problems.append(f"palm-sync is at {commit[:8] or 'an unknown version'}, "
                        f"tested with {TESTED_COMMIT[:8]}")
    if tk.TkVersion < 8.6:
        problems.append(f"Tk {tk.TkVersion} is too old, 8.6 or newer is needed")
    return problems
ALL, PRIVATE = "All", "Private records"

def find_node():
    """Apps started from Finder get a short PATH, so use the path saved by setup."""
    saved = PS_DIR / "node-path"
    if saved.exists() and Path(saved.read_text().strip()).exists():
        return saved.read_text().strip()
    return shutil.which("node") or "/opt/homebrew/bin/node"
VERSION = "2.10"

def build_time():
    """Time of the compiled executable (PyInstaller), otherwise of this script file."""
    f = Path(sys.executable if getattr(sys, "frozen", False) else __file__)
    return dt.datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")

SYNC_JS = r"""
const fs = require('fs'), ps = require(process.env.PALM_SYNC_DIR + '/dist');
// not re-exported by palm-sync's index, so load it from its own file
const {NodeDatabaseStorage} =
  require(process.env.PALM_SYNC_DIR + '/dist/database-storage/node-database-storage');
exports.run = async (c) => {
  const job = JSON.parse(fs.readFileSync(process.env.PALM_JOB));
  if (c.userInfo.userName !== job.user) throw new Error('Wrong Palm: ' + c.userInfo.userName);
  fs.writeFileSync(job.palm, c.userInfo.password.toString('hex'), {mode: 0o600});
  await c.execute(ps.DlpOpenConduitReqType.with({}));
  for (const op of job.ops) {
    const mode = new ps.DlpOpenDBMode();
    mode.read = true; mode.write = true; mode.secret = true;
    const {dbId} = await c.execute(ps.DlpOpenDBReqType.with({mode, name: op.db}));
    let id = op.id > 0 ? op.id : 0, same = true;
    if (id) {
      try {
        const r = await c.execute(ps.DlpReadRecordByIDReqType.with({dbId, recordId: id}));
        same = !r.attributes.delete && r.data.toString('base64') === op.orig;
      } catch (e) { same = false; }
    }
    if (op.data === null) {
      if (same && id) await c.execute(ps.DlpDeleteRecordReqType.with({dbId, recordId: id}));
      else if (id) console.log('CONFLICT: changed on Palm, not deleted (' + op.db + ')');
    } else {
      if (!same) { id = 0; console.log('CONFLICT: changed on Palm, keeping both (' + op.db + ')'); }
      const attributes = new ps.DlpRecordAttrs();
      attributes.dirty = true; attributes.secret = op.secret;
      await c.execute(ps.DlpWriteRecordReqType.with({dbId, recordId: id, attributes,
        category: op.category, data: Buffer.from(op.data, 'base64')}));
    }
    await c.execute(ps.DlpCloseDBReqType.with({dbId}));
    console.log('APPLIED ' + op.key);
  }
  const store = new NodeDatabaseStorage(job.dir, true);
  for (const db of ['MemoDB', 'AddressDB', 'ToDoDB', 'DatebookDB'])
    await ps.readDbToFile(c, db, store);
  console.log('REFRESHED');
};
"""

# ---------- record formats: decode to a dict of fields, encode back ----------
def dec(b): return b.decode(ENC, "replace")
def enc(s): return s.replace("\0", "").encode(ENC, "replace") + b"\0"
def day(v): return "" if v == 0xFFFF else f"{(v >> 9) + 1904:04}-{(v >> 5) & 15:02}-{v & 31:02}"

def pday(s):
    if not s.strip(): return 0xFFFF
    d = dt.date.fromisoformat(s.strip())
    if not 1904 <= d.year <= 2031: raise ValueError("Year must be 1904-2031")
    return (d.year - 1904) << 9 | d.month << 5 | d.day

def memo_dec(r): return {"Text": dec(r.split(b"\0")[0])}
def memo_enc(f, old):
    b = enc(f["Text"])
    if not 1 < len(b) <= 4096: raise ValueError("Memo must be 1-4095 characters")
    return b

def todo_dec(r):
    due, pr = struct.unpack_from(">HB", r)
    d, n = (r[3:].split(b"\0") + [b"", b""])[:2]
    return {"Task": dec(d), "Done": "yes" if pr & 0x80 else "no",
            "Priority": str(pr & 0x7F), "Due": day(due), "Note": dec(n)}
def todo_enc(f, old):
    p = int(f["Priority"])
    if not 1 <= p <= 5: raise ValueError("Priority must be 1-5")
    return struct.pack(">HB", pday(f["Due"]), p | (0x80 if f["Done"] == "yes" else 0)) \
        + enc(f["Task"]) + enc(f["Note"])

NAMES = ["Last", "First", "Company", "Phone 1", "Phone 2", "Phone 3", "Phone 4", "Phone 5",
         "Address", "City", "State", "Zip", "Country", "Title", "Custom 1", "Custom 2",
         "Custom 3", "Custom 4", "Note"]
LABELS = ["Work", "Home", "Fax", "Other", "E-mail", "Main", "Pager", "Mobile"]
def addr_dec(r):
    opts, flags = struct.unpack_from(">II", r)
    parts = iter(r[9:].split(b"\0"))
    f = {n: dec(next(parts)) if flags >> i & 1 else "" for i, n in enumerate(NAMES)}
    for i in range(5):
        f[f"Label {i+1}"] = LABELS[(opts >> 4 * i & 15) % 8]
    f["Show in list"] = f"Phone {min(opts >> 20 & 15, 4) + 1}"
    return f
def addr_enc(f, old):
    opts = struct.unpack_from(">I", old)[0] if old else 0
    flags, body, company = 0, b"", 0
    for i in range(5):
        opts = opts & ~(15 << 4 * i) | LABELS.index(f[f"Label {i+1}"]) << 4 * i
    opts = opts & ~(15 << 20) | (int(f["Show in list"].split()[1]) - 1) << 20
    for i, n in enumerate(NAMES):
        if f[n]:
            if n == "Company": company = len(body) + 1
            flags |= 1 << i
            body += enc(f[n])
    if not flags: raise ValueError("Contact is empty")
    return struct.pack(">IIB", opts, flags, company if company < 256 else 0) + body

REPEAT = {1: "daily", 2: "weekly", 3: "monthly (weekday)", 4: "monthly", 5: "yearly"}
UNIT = "mhd"
def event_parts(r):
    sh, sm, eh, em, d, fl = struct.unpack_from(">BBBBHB", r)
    p, alarm, rep, exc = 8, b"", b"", b""
    if fl & 0x40: alarm, p = r[p:p+2], p + 2
    if fl & 0x20: rep, p = r[p:p+8], p + 8
    if fl & 0x08:
        size = 2 + 2 * struct.unpack_from(">H", r, p)[0]
        exc, p = r[p:p+size], p + size
    rest = r[p:].split(b"\0") + [b"", b""]
    desc = rest.pop(0) if fl & 0x04 else b""
    note = rest.pop(0) if fl & 0x10 else b""
    return sh, sm, eh, em, d, alarm, rep, exc, desc, note
def event_dec(r):
    sh, sm, eh, em, d, alarm, rep, exc, desc, note = event_parts(r)
    return {"Date": day(d), "Start": "" if sh == 255 else f"{sh:02}:{sm:02}",
            "End": "" if sh == 255 else f"{eh:02}:{em:02}", "Description": dec(desc),
            "Alarm": f"{alarm[0]} {UNIT[alarm[1]]}" if alarm else "",
            "Repeat": REPEAT.get(rep[0], "none") if rep else "none", "Note": dec(note)}
def event_enc(f, old):
    d = pday(f["Date"])
    if d == 0xFFFF: raise ValueError("Date is required")
    times = [255] * 4
    if f["Start"].strip():
        a = dt.datetime.strptime(f["Start"].strip(), "%H:%M")
        z = dt.datetime.strptime(f["End"].strip() or f["Start"].strip(), "%H:%M")
        if z < a: raise ValueError("End is before start")
        times = [a.hour, a.minute, z.hour, z.minute]
    alarm = rep = exc = b""
    if f["Alarm"].strip():
        n, u = f["Alarm"].split()
        alarm = bytes([int(n), UNIT.index(u)])
    if old and f["Repeat"] == event_dec(old)["Repeat"]:
        rep, exc = event_parts(old)[6:8]           # keep frequency, end date, skips
    elif f["Repeat"] != "none":
        kind = next(k for k, v in REPEAT.items() if v == f["Repeat"])
        date = dt.date.fromisoformat(f["Date"].strip())
        dow = (date.weekday() + 1) % 7              # Sunday = 0
        on = 1 << dow if kind == 2 else min((date.day - 1) // 7, 4) * 7 + dow if kind == 3 else 0
        rep = struct.pack(">BBHBBBB", kind, 0, 0xFFFF, 1, on, 0, 0)
    note = enc(f["Note"]) if f["Note"] else b""
    fl = (0x80 if times[0] != 255 else 0) | (0x40 if alarm else 0) | (0x20 if rep else 0) \
        | (0x10 if note else 0) | (0x08 if exc else 0) | 0x04
    return struct.pack(">BBBBHBB", *times, d, fl, 0) + alarm + rep + exc + enc(f["Description"]) + note

VIEWS = {  # tab: database, decoder, encoder, blank form, list title
    "Memos": ("MemoDB", memo_dec, memo_enc, {"Text": ""},
              lambda f: f["Text"].split("\n")[0]),
    "Address": ("AddressDB", addr_dec, addr_enc,
                 {**{n: "" for n in NAMES}, **{f"Label {i+1}": LABELS[i] for i in range(5)},
                  "Show in list": "Phone 1"},
                 lambda f: (", ".join(filter(None, (f["Last"], f["First"]))) or f["Company"])
                 + (f"   {f[f['Show in list']]}" if f[f["Show in list"]] else "")),
    "To Do": ("ToDoDB", todo_dec, todo_enc,
              {"Task": "", "Done": "no", "Priority": "1", "Due": "", "Note": ""},
              lambda f: f"[{'x' if f['Done'] == 'yes' else ' '}] {f['Task']}"),
    "Calendar": ("DatebookDB", event_dec, event_enc,
                 {"Date": "", "Start": "", "End": "", "Description": "", "Alarm": "",
                  "Repeat": "none", "Note": ""},
                 lambda f: f"{f['Date']} {f['Start']}  {f['Description']}"),
}
HINTS = {"Due": "YYYY-MM-DD", "Date": "YYYY-MM-DD", "Start": "HH:MM, blank = all day",
         "End": "HH:MM", "Alarm": "e.g. 10 m, 2 h, 1 d"}

def read_pdb(path):
    """Return ({id: record}, category names)."""
    if not path.exists(): return {}, ["Unfiled"]
    b = path.read_bytes()
    app = struct.unpack_from(">I", b, 52)[0]
    cats = [dec(b[app+2+16*i:app+18+16*i].split(b"\0")[0]) for i in range(16)] if app else ["Unfiled"]
    ent = [struct.unpack_from(">II", b, 78 + 8*i) for i in range(struct.unpack_from(">H", b, 76)[0])]
    ends = [e[0] for e in ent[1:]] + [len(b)]
    out = {}
    for (off, word), end in zip(ent, ends):
        attr, uid = word >> 24, word & 0xFFFFFF
        if not attr & 0x80 and end > off:
            raw = base64.b64encode(b[off:end]).decode()
            out[uid] = dict(db=path.stem, id=uid, orig=raw, data=raw,
                            category=attr & 15, secret=bool(attr & SECRET))
    return out, cats

# ---------- GUI ----------
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Palm Desk"); self.geometry("960x680")
        self.proc, self.q, self.tabs, self.pending = None, queue.Queue(), {}, {}
        top = ttk.Frame(self, padding=6); top.pack(fill="x")
        ttk.Label(top, text="HotSync user:").pack(side="left")
        self.user = tk.StringVar()
        ttk.Entry(top, textvariable=self.user, width=16).pack(side="left", padx=4)
        self.buttons = []
        for label, cmd in (("Load", self.load), ("Device info", self.info), ("SYNC", self.sync),
                           ("Full backup", self.backup), ("Install / restore", self.install),
                           ("Password", self.manage_password), ("Lock", self.lock)):
            b = ttk.Button(top, text=label, command=cmd); b.pack(side="left", padx=2)
            self.buttons.append(b)
        ttk.Button(top, text="Cancel", command=self.cancel).pack(side="right")
        bar = ttk.Frame(self, padding=(6, 0)); bar.pack(fill="x")
        for label, cmd in (("New", self.new), ("Edit", self.edit), ("Delete", self.delete),
                           ("Export CSV", self.export), ("Copy address", self.copy_address),
                           ("About", self.about)):
            ttk.Button(bar, text=label, command=cmd).pack(side="left", padx=2)
        ttk.Label(bar, text="Search:").pack(side="left", padx=8)
        self.find = tk.StringVar()
        self.find.trace_add("write", lambda *a: self.refresh())
        ttk.Entry(bar, textvariable=self.find).pack(side="left")
        ttk.Label(bar, text="Category:").pack(side="left", padx=8)
        self.catbox = ttk.Combobox(bar, state="readonly", width=18)
        self.catbox.pack(side="left")
        self.catbox.bind("<<ComboboxSelected>>", lambda e: self.choose_category())
        self.status = ttk.Label(bar); self.status.pack(side="right")
        self.nb = ttk.Notebook(self); self.nb.pack(fill="both", expand=True, padx=6)
        for name in VIEWS:
            pane = ttk.PanedWindow(self.nb, orient="horizontal"); self.nb.add(pane, text=name)
            left = ttk.Frame(pane)
            lb = tk.Listbox(left, width=40, exportselection=False)
            sb = ttk.Scrollbar(left, orient="vertical", command=lb.yview)
            lb.config(yscrollcommand=sb.set)
            sb.pack(side="right", fill="y")
            lb.pack(side="left", fill="both", expand=True)
            tx = scrolledtext.ScrolledText(pane, wrap="word", state="disabled")
            pane.add(left, weight=1); pane.add(tx, weight=2)
            lb.bind("<<ListboxSelect>>", lambda e: self.show())
            lb.bind("<Double-1>", lambda e: self.edit())
            self.tabs[name] = dict(lb=lb, tx=tx, rows=[], base={}, cats=["Unfiled"],
                                   filter=ALL)
        self.nb.bind("<<NotebookTabChanged>>", lambda e: self.sync_catbox())
        self.log = scrolledtext.ScrolledText(self, height=8); self.log.pack(fill="x", padx=6, pady=6)
        # Mac menu and keyboard conventions
        self.createcommand("tkAboutDialog", self.about)
        self.bind("<Command-n>", lambda e: self.new())
        self.bind("<Command-e>", lambda e: self.edit())
        for t in self.tabs.values():
            t["lb"].bind("<BackSpace>", lambda e: self.delete())
        cfg = DATA / "user.txt"
        if cfg.exists(): self.user.set(cfg.read_text().strip())
        self.withdraw()                 # show no data before the password is given
        if not self.unlock():
            self.destroy()
            raise SystemExit
        self.deiconify()
        self.load(); self.after(100, self.poll)
        for problem in version_problems():
            self.write(f"WARNING: {problem}. Run setup_mac.sh to repair.\n")

    def ask(self, title, prompt):
        """Own password dialog: tkinter.simpledialog crashes on macOS with newer Tk."""
        w, result = tk.Toplevel(self), []
        w.title(title); w.resizable(False, False)
        if self.winfo_viewable():
            w.transient(self)
        ttk.Label(w, text=prompt, padding=12).pack(anchor="w")
        entry = ttk.Entry(w, show="*", width=34); entry.pack(padx=12, fill="x")
        def ok(event=None):
            result.append(entry.get()); w.destroy()
        row = ttk.Frame(w, padding=12); row.pack(anchor="e")
        ttk.Button(row, text="Cancel", command=w.destroy).pack(side="left", padx=4)
        ttk.Button(row, text="OK", command=ok).pack(side="left")
        w.bind("<Return>", ok); w.bind("<Escape>", lambda e: w.destroy())
        w.lift(); entry.focus_force()
        self.grab(w)
        self.wait_window(w)
        return result[0] if result else None

    def unlock(self):
        """True if the app may be shown."""
        try:
            record = read_password()
            if record is None:              # first start
                self.new_password(first=True)
                return True
            if not record:
                return True
            for left in (2, 1, 0):
                password = self.ask("Palm Desk", "Password:")
                if password is None:
                    return False
                if password_ok(password):
                    return True
                messagebox.showerror("Palm Desk", f"Wrong password. Attempts left: {left}")
        except (OSError, ValueError, KeyError) as ex:
            messagebox.showerror("Password file problem", f"{password_file()}\n{ex}")
        return False

    def new_password(self, first=False):
        note = "\n(Cancel = use without a password)" if first else ""
        while True:
            one = self.ask("New password", "New password, at least 4 characters:" + note)
            if one is None:
                if first: write_password("")
                return
            if len(one) >= 4 and one == self.ask("New password", "Repeat the password:"):
                write_password(one)
                return messagebox.showinfo("Password", "Password saved.")
            messagebox.showerror("Password", "Too short, or the two entries differ.")

    def manage_password(self):
        if read_password():
            old = self.ask("Password", "Current password:")
            if old is None: return
            if not password_ok(old):
                return messagebox.showerror("Password", "Wrong password.")
        name = self.user.get().strip()
        saved = DATA / name / "palm_password.hex"
        digest = saved.read_text().strip() if name and saved.exists() else ""
        if digest and messagebox.askyesno("Password", "Use your Palm's password for this app?"):
            typed = self.ask("Palm password", "Password set on the Palm:")
            if typed is None: return
            if not hmac.compare_digest(digest, palm_hash(typed)):
                return messagebox.showerror("Password", "It does not match what the Palm "
                                            "reported at the last SYNC. Nothing was changed.")
            DATA.mkdir(parents=True, exist_ok=True)
            password_file().write_text(json.dumps({"palm": digest}))
            password_file().chmod(0o600)
            return messagebox.showinfo("Password", "The app now uses your Palm password.")
        if read_password():
            choice = messagebox.askyesnocancel("Password", "Yes = set a new app password\n"
                                               "No = remove the password")
            if choice is False:
                write_password("")
                return messagebox.showinfo("Password", "Password removed.")
            if not choice: return
        self.new_password()

    def follow_palm_password(self, d):
        """After SYNC, pick up a password that was changed on the Palm."""
        saved, record = d / "palm_password.hex", read_password()
        if record and "palm" in record and saved.exists():
            digest = saved.read_text().strip()
            if digest and digest != record["palm"]:
                password_file().write_text(json.dumps({"palm": digest}))
                self.write("The Palm password changed; the app now uses the new one.\n")

    def lock(self):
        if not read_password():
            return messagebox.showinfo("Lock", "Set a password first (Password button).")
        self.withdraw()
        if self.unlock():
            self.deiconify()
        else:
            self.destroy()

    def write(self, s):
        self.log.insert("end", s); self.log.see("end")

    def userdir(self):
        name = self.user.get().strip()
        if not name or "/" in name or name in (".", ".."):
            messagebox.showwarning("User", "Enter the HotSync user name (see Device info).")
            return None
        (DATA / name).mkdir(parents=True, exist_ok=True)
        (DATA / "user.txt").write_text(name)
        return DATA / name

    def load(self):
        self.pending, self.loaded = {}, None
        for t in self.tabs.values(): t["base"], t["cats"] = {}, ["Unfiled"]
        if self.user.get().strip() and (d := self.userdir()):
            self.loaded = d
            for name, t in self.tabs.items():
                t["base"], t["cats"] = read_pdb(d / "backup" / f"{VIEWS[name][0]}.pdb")
            if (d / "pending.json").exists():
                self.pending = json.loads((d / "pending.json").read_text())
        self.refresh()

    def save_pending(self):
        tmp = self.loaded / "pending.tmp"
        tmp.write_text(json.dumps(self.pending)); tmp.replace(self.loaded / "pending.json")

    def refresh(self):
        if not self.tabs: return
        needle = self.find.get().lower()
        for name, t in self.tabs.items():
            db, decode, _, _, title = VIEWS[name]
            recs = {f"{db}:{i}": r for i, r in t["base"].items()}
            recs.update({k: r for k, r in self.pending.items() if r["db"] == db})
            rows = []
            for key, r in recs.items():
                if r["data"] is None: continue
                try:
                    f = decode(base64.b64decode(r["data"]))
                except Exception as ex:
                    self.write(f"Skipped unreadable record {key}: {ex}\n"); continue
                cat = t["cats"][r["category"]] if r["category"] < len(t["cats"]) else ""
                if t["filter"] == PRIVATE:
                    wanted = r["secret"]
                else:
                    wanted = t["filter"] in (ALL, cat)
                if wanted and needle in " ".join(f.values()).lower():
                    mark = "* " if key in self.pending else ""
                    rows.append((title(f).lower(), mark + title(f), key, r, f))
            t["rows"] = sorted(rows, key=lambda x: x[0])
            t["lb"].delete(0, "end")
            for row in t["rows"]: t["lb"].insert("end", row[1])
            t["tx"].config(state="normal"); t["tx"].delete("1.0", "end")
            t["tx"].config(state="disabled")
        self.sync_catbox()
        self.status.config(text=f"{len(self.pending)} unsynced change(s)")

    def sync_catbox(self):
        """Show the category list and current choice of the visible tab."""
        t = self.tabs[self.nb.tab(self.nb.select(), "text")]
        self.catbox.config(values=[ALL, *[c for c in t["cats"] if c], PRIVATE])
        self.catbox.set(t["filter"])

    def choose_category(self):
        self.tabs[self.nb.tab(self.nb.select(), "text")]["filter"] = self.catbox.get()
        self.refresh()

    def current(self):
        name = self.nb.tab(self.nb.select(), "text")
        t = self.tabs[name]; sel = t["lb"].curselection()
        return name, t, t["rows"][sel[0]] if sel else None

    def show(self):
        name, t, row = self.current()
        if not row: return
        cat = t["cats"][row[3]["category"]] if row[3]["category"] < len(t["cats"]) else ""
        f = row[4]
        if name == "Address":
            phones = [f"{f[f'Label {i}']}: {f[f'Phone {i}']}" for i in range(1, 6) if f[f"Phone {i}"]]
            extra = [f"{k}: {f[k]}" for k in NAMES[13:] if f[k]]
            lines = [f"{f['First']} {f['Last']}".strip(), f["Title"] and f"Title: {f['Title']}",
                     f["Company"], "", *phones, "", self.mailing(f), "",
                     *[x for x in extra if not x.startswith("Title:")]]
            lines = "\n".join(lines)
        else:
            lines = "\n".join(f"{k}: {v}" for k, v in f.items() if v)
        body = f"Category: {cat}\n\n{lines}"
        t["tx"].config(state="normal"); t["tx"].delete("1.0", "end")
        t["tx"].insert("1.0", body); t["tx"].config(state="disabled")

    def mailing(self, f):
        city = " ".join(filter(None, (f["City"], f["State"], f["Zip"])))
        return "\n".join(filter(None, (f["Address"], city, f["Country"])))

    def copy_address(self):
        name, _, row = self.current()
        if name != "Address" or not row:
            return messagebox.showinfo("Copy address", "Select an entry on the Address tab first.")
        f = row[4]
        who = f"{f['First']} {f['Last']}".strip()
        self.clipboard_clear()
        self.clipboard_append("\n".join(filter(None, (who, f["Company"], self.mailing(f)))))

    def about(self):
        messagebox.showinfo("About Palm Desk",
            f"Palm Desk {VERSION}\nPalm Zire 21 companion using palm-sync\n\n"
            f"Build: {build_time()}\npalm-sync {palm_sync_commit()[:8] or 'unknown'}\nPython {platform.python_version()}, Tk {tk.TkVersion}")

    def new(self): self.form(None)
    def edit(self):
        if row := self.current()[2]: self.form(row)

    def form(self, row):
        if self.proc or not (d := self.userdir()): return
        if d != self.loaded: self.load(); return
        name, t, _ = self.current()
        db, _, encode, blank, _ = VIEWS[name]
        rec = row[3] if row else dict(db=db, id=-int(dt.datetime.now().timestamp() * 1000),
                                      orig=None,
                                      category=t["cats"].index(t["filter"]) if t["filter"] in t["cats"] else 0,
                                      secret=t["filter"] == PRIVATE)
        old = base64.b64decode(rec["data"]) if row else None
        values = row[4] if row else blank
        w = tk.Toplevel(self); w.title(f"{'Edit' if row else 'New'} - {name}"); w.transient(self)
        body = self.scrollable(w)
        body.columnconfigure(1, weight=1)
        choices = {"Done": ["no", "yes"], "Priority": list("12345"),
                   "Repeat": ["none", *REPEAT.values()],
                   **{f"Label {i+1}": LABELS for i in range(5)},
                   "Show in list": [f"Phone {i+1}" for i in range(5)]}
        fields = {}
        for n, key in enumerate(blank):
            hint = f" ({HINTS[key]})" if key in HINTS else ""
            ttk.Label(body, text=key + hint).grid(row=n, column=0, sticky="nw", padx=4)
            if key in ("Text", "Note"):
                x = scrolledtext.ScrolledText(body, width=50, height=14 if key == "Text" else 3, wrap="word")
                x.insert("1.0", values[key]); get = lambda x=x: x.get("1.0", "end-1c")
            else:
                if key in choices:
                    x = ttk.Combobox(body, values=choices[key], state="readonly"); x.set(values[key])
                else:
                    x = ttk.Entry(body); x.insert(0, values[key])
                get = x.get
            x.grid(row=n, column=1, sticky="ew", padx=4, pady=1); fields[key] = get
        n = len(blank)
        cats = [c for c in t["cats"] if c] or ["Unfiled"]
        cat = ttk.Combobox(body, values=cats, state="readonly")
        cat.set(t["cats"][rec["category"]] if rec["category"] < len(t["cats"]) else cats[0])
        ttk.Label(body, text="Category").grid(row=n, column=0, sticky="w", padx=4)
        cat.grid(row=n, column=1, sticky="ew", padx=4)
        secret = tk.BooleanVar(value=rec["secret"])
        ttk.Checkbutton(body, text="Private", variable=secret).grid(row=n+1, column=1, sticky="w")
        def save():
            try:
                data = encode({k: g() for k, g in fields.items()}, old)
                if len(data) > 65000: raise ValueError("Record is too large")
            except (ValueError, StopIteration, IndexError) as ex:
                return messagebox.showerror("Check the fields", str(ex), parent=w)
            key = row[2] if row else f"{db}:{rec['id']}"
            self.pending[key] = {**rec, "key": key, "data": base64.b64encode(data).decode(),
                                 "category": t["cats"].index(cat.get()) if cat.get() in t["cats"] else 0,
                                 "secret": secret.get()}
            self.save_pending(); w.destroy(); self.refresh()
        ttk.Button(w, text="Save", command=save).grid(row=1, column=0, columnspan=2,
                                                     sticky="e", padx=4, pady=4)
        self.fit(w, body)
        self.grab(w)

    def scrollable(self, w):
        """A frame inside window w that scrolls vertically; row 1 of w stays for buttons."""
        bg = ttk.Style().lookup("TFrame", "background")
        canvas = tk.Canvas(w, highlightthickness=0, background=bg)
        bar = ttk.Scrollbar(w, orient="vertical", command=canvas.yview)
        canvas.config(yscrollcommand=bar.set)
        canvas.grid(row=0, column=0, sticky="nsew"); bar.grid(row=0, column=1, sticky="ns")
        w.rowconfigure(0, weight=1); w.columnconfigure(0, weight=1)
        body = ttk.Frame(canvas)
        item = canvas.create_window(0, 0, window=body, anchor="nw")
        body.bind("<Configure>", lambda e: canvas.config(scrollregion=(0, 0, e.width, e.height)))
        canvas.bind("<Configure>", lambda e: canvas.itemconfig(item, width=e.width))
        def wheel(e):
            if isinstance(e.widget, tk.Text) or body.winfo_reqheight() <= canvas.winfo_height():
                return                      # text boxes scroll themselves
            up = e.num == 4 or e.delta > 0
            canvas.yview_scroll(-1 if up else 1, "units")
        for event in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            w.bind(event, wheel)
        canvas.config(yscrollincrement=20)
        return body

    def fit(self, w, body):
        """Size the window to the form, but never taller than the screen allows."""
        body.update_idletasks()
        w.nametowidget(body.winfo_parent()).config(
            width=body.winfo_reqwidth(),
            height=min(body.winfo_reqheight(), self.winfo_screenheight() - 220))

    def grab(self, w):
        """Make the form modal once the desktop has actually shown it."""
        if not w.winfo_exists():
            return
        try:
            w.grab_set()
        except tk.TclError:            # not viewable yet (GNOME / Wayland)
            self.after(50, self.grab, w)

    def report_callback_exception(self, kind, value, tb):
        self.write(f"ERROR: {kind.__name__}: {value}\n")
        messagebox.showerror("Error", f"{kind.__name__}: {value}")

    def delete(self):
        row = self.current()[2]
        if self.proc or not row or self.userdir() != self.loaded: return
        if not messagebox.askyesno("Delete", f"Delete '{row[1]}' at the next SYNC?"): return
        key, rec = row[2], row[3]
        if rec["id"] < 0: self.pending.pop(key)
        else: self.pending[key] = {**rec, "key": key, "data": None}
        self.save_pending(); self.refresh()

    def export(self):
        name, t, _ = self.current()
        if t["rows"] and (p := filedialog.asksaveasfilename(defaultextension=".csv")):
            with open(p, "w", newline="", encoding="utf-8") as fh:
                out = csv.DictWriter(fh, list(VIEWS[name][3])); out.writeheader()
                out.writerows(r[4] for r in t["rows"])

    def run(self, args, env=None, done=None):
        if self.proc: return
        e = dict(os.environ, PALM_SYNC_DIR=str(PS_DIR), DEBUG_COLORS="0",
                 DEBUG="palm-sync:cli,palm-sync:sync-file,palm-sync:sync-server", **(env or {}))
        try:
            self.proc = subprocess.Popen([find_node(), str(CLI), "--usb", *args], env=e, text=True,
                errors="replace", stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                start_new_session=True)
        except OSError as ex:
            return messagebox.showerror("Cannot start", str(ex))
        for b in self.buttons: b.state(["disabled"])
        self.write("\n>>> Press HotSync on the Palm now.\n")
        def reader(p):
            out = []
            for line in p.stdout:
                out.append(line); self.q.put(("line", line))
            self.q.put(("end", (p.wait(), "".join(out), done)))
        threading.Thread(target=reader, args=(self.proc,), daemon=True).start()

    def poll(self):
        while not self.q.empty():
            kind, val = self.q.get()
            if kind == "line": self.write(val); continue
            code, out, done = val
            self.proc = None
            for b in self.buttons: b.state(["!disabled"])
            self.write(f"--- finished (exit code {code}) ---\n")
            if done: done(out)
        self.after(100, self.poll)

    def cancel(self):
        if self.proc: os.killpg(self.proc.pid, signal.SIGTERM)

    def info(self):
        def got(out):
            for line in out.splitlines():
                if "User name:" in line:
                    self.user.set(line.split(":", 1)[1].strip()); self.load()
        self.run(["info"], done=got)

    def sync(self):
        if self.proc or not (d := self.userdir()): return
        if d != self.loaded: self.load()
        (d / "backup").mkdir(exist_ok=True)
        tmp = Path(tempfile.mkdtemp())
        (tmp / "sync.js").write_text(SYNC_JS)
        (tmp / "job.json").write_text(json.dumps(
            dict(user=d.name, dir=str(d / "backup"), palm=str(d / "palm_password.hex"), ops=list(self.pending.values()))))
        def done(out):
            for line in out.splitlines():
                if line.startswith("APPLIED "): self.pending.pop(line[8:], None)
            self.save_pending(); self.load()
            self.follow_palm_password(d)
            if "REFRESHED" not in out:
                messagebox.showwarning("Sync incomplete", "Unsent changes are kept. See the log.")
        self.run(["run", str(tmp / "sync.js")], {"PALM_JOB": str(tmp / "job.json")}, done)

    def backup(self):
        if d := self.userdir():
            self.run(["pull", "--ram", "-o", str(d / "snapshots" / f"{dt.datetime.now():%Y%m%d-%H%M%S}")])

    def install(self):
        files = filedialog.askopenfilenames(filetypes=[("Palm files", "*.prc *.pdb *.PRC *.PDB")])
        if files and messagebox.askyesno("Install", "Same-named databases on the Palm will be "
                                         "REPLACED. Continue?"):
            self.run(["push", *files])

if __name__ == "__main__":
    App().mainloop()
