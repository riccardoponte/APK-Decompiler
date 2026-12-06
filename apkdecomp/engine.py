"""Motore di decompilazione APK / APKS (androguard, puro Python).

Produce nella cartella di output:
  REPORT.md                 riepilogo (package, versioni, permessi, componenti, librerie, URL…)
  AndroidManifest.xml       manifest decodificato (dell'APK principale)
  manifests/                manifest decodificati degli split APK (solo per .apks)
  sources/                  codice Java ricostruito (una classe per file)
  resources/                strings.xml dalla tabella risorse + XML binari decodificati (layout, ecc.)
  strings/                  stringhe dei dex (dell'app / tutte) e URL trovati
  raw/                      contenuto originale dell'APK / degli APK (immagini, asset, librerie native, dex)
"""
from __future__ import annotations

import os
import re
import shutil
import struct
import tempfile
import threading
import time
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

SUPPORTED_EXTS = (".apk", ".apks")

LIBRARY_PREFIXES = (
    "android.", "androidx.", "kotlin.", "kotlinx.", "java.", "javax.", "dalvik.", "org.intellij.",
    "org.jetbrains.", "com.google.", "com.android.", "okhttp3.", "okio.", "retrofit2.", "com.squareup.",
    "io.reactivex.", "org.json.", "org.apache.", "coil.", "coil3.", "io.ktor.", "dagger.", "javax.inject.",
    "com.facebook.", "com.bumptech.", "io.coil_kt.", "org.chromium.", "com.airbnb.", "_COROUTINE.",
    "org.slf4j.", "ch.qos.", "com.fasterxml.", "io.grpc.", "com.jakewharton.", "timber.", "org.koin.",
    "net.sqlcipher.", "org.bouncycastle.", "kotlinx.", "io.sentry.", "com.crashlytics.", "META-INF.",
)

KNOWN_LIBRARIES = {
    "androidx.compose": "Jetpack Compose", "androidx.room": "Room (database)",
    "androidx.lifecycle": "AndroidX Lifecycle / ViewModel", "androidx.navigation": "Navigation",
    "androidx.datastore": "DataStore", "androidx.work": "WorkManager", "androidx.media3": "Media3 / ExoPlayer",
    "com.google.android.exoplayer2": "ExoPlayer", "kotlinx.coroutines": "Kotlin Coroutines",
    "kotlinx.serialization": "Kotlinx Serialization", "okhttp3": "OkHttp", "retrofit2": "Retrofit",
    "com.squareup.moshi": "Moshi", "com.google.gson": "Gson", "coil": "Coil", "coil3": "Coil 3",
    "com.bumptech.glide": "Glide", "com.google.firebase": "Firebase", "com.google.android.gms": "Google Play Services",
    "io.ktor": "Ktor", "dagger": "Dagger / Hilt", "org.koin": "Koin", "io.reactivex": "RxJava",
    "com.facebook": "Facebook SDK", "io.sentry": "Sentry", "com.airbnb.lottie": "Lottie",
}

URL_RE = re.compile(r"https?://[^\s\"'<>\\]{4,}")
ProgressCb = Callable[[float, str], None]
LogCb = Callable[[str], None]


class Cancelled(Exception):
    pass


@dataclass
class Options:
    scope_all_code: bool = False     # False = solo codice dell'app
    extract_strings: bool = True
    decode_resources: bool = True
    copy_raw: bool = True


@dataclass
class PackageInfo:
    kind: str                                    # "apk" o "apks"
    apks: list[str] = field(default_factory=list)
    skipped_standalones: int = 0


@dataclass
class Result:
    out_dir: Path
    package: str = ""
    app_name: str = ""
    classes_ok: int = 0
    classes_failed: int = 0
    seconds: float = 0.0
    report_path: Path | None = None
    errors: list[str] = field(default_factory=list)
    is_apks: bool = False
    apks_count: int = 1


@dataclass
class _ApkUnit:
    entry_name: str
    folder_name: str
    path: Path
    apk: object
    size: int
    split_name: str = ""
    is_base: bool = False


# ------------------------------------------------------------------ utilità
def _long(p: Path) -> str:
    """Percorso utilizzabile anche oltre i 260 caratteri su Windows."""
    s = str(p.resolve())
    if os.name == "nt" and not s.startswith("\\\\?\\"):
        s = "\\\\?\\" + s
    return s


def _write(p: Path, data: bytes | str):
    os.makedirs(_long(p.parent), exist_ok=True)
    mode = "wb" if isinstance(data, bytes) else "w"
    kw = {} if isinstance(data, bytes) else {"encoding": "utf-8", "newline": "\n"}
    with open(_long(p), mode, **kw) as fh:
        fh.write(data)


def _safe_part(s: str) -> str:
    s = re.sub(r'[<>:"|?*\x00-\x1f]', "_", s)
    return s[:150] or "_"


def _is_ignored_zip_entry(name: str) -> bool:
    norm = name.replace("\\", "/")
    if not norm or norm.endswith("/"):
        return True
    parts = norm.split("/")
    return any(p == "__MACOSX" for p in parts) or parts[-1].startswith("._")


def _select_apks_entries(names: list[str]) -> tuple[list[str], int]:
    """Seleziona gli APK in un archivio .apks (ignora standalones/ se splits/ è presente)."""
    apks = [n for n in names if not _is_ignored_zip_entry(n) and n.lower().endswith(".apk")]
    if not apks:
        return [], 0
    has_splits = any(n.replace("\\", "/").lower().startswith("splits/") for n in apks)
    if has_splits:
        kept = [n for n in apks if not n.replace("\\", "/").lower().startswith("standalones/")]
        return kept, len(apks) - len(kept)
    return apks, 0


def _unique_folder_names(entries: list[str]) -> dict[str, str]:
    stems = [Path(e.replace("\\", "/")).stem for e in entries]
    counts = Counter(s.lower() for s in stems)
    used: set[str] = set()
    mapping: dict[str, str] = {}
    for entry, stem in zip(entries, stems):
        if counts[stem.lower()] == 1:
            cand = _safe_part(stem)
        else:
            norm = entry.replace("\\", "/")
            if norm.lower().endswith(".apk"):
                norm = norm[:-4]
            cand = _safe_part(norm.replace("/", "_"))
        base_cand = cand
        n = 2
        while cand.lower() in used:
            cand = f"{base_cand}_{n}"
            n += 1
        used.add(cand.lower())
        mapping[entry] = cand
    return mapping


def inspect_package(path: str) -> PackageInfo | None:
    """Verifica se il file è un APK singolo o un archivio APKS valido."""
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            if "AndroidManifest.xml" in names:
                return PackageInfo(kind="apk", apks=[Path(path).name])
            entries, skipped = _select_apks_entries(names)
            if not entries:
                return None
            valid: list[str] = []
            for entry in entries:
                try:
                    info = z.getinfo(entry)
                    with z.open(info) as sub_fh:
                        if info.compress_type == zipfile.ZIP_STORED:
                            with zipfile.ZipFile(sub_fh) as sub_z:
                                if "AndroidManifest.xml" in sub_z.namelist():
                                    valid.append(entry)
                        else:
                            # Verifica rapida senza decomprimere l'intero APK nel thread UI
                            if sub_fh.read(4) == b"PK\x03\x04":
                                valid.append(entry)
                except Exception:  # noqa: BLE001
                    continue
            if not valid:
                return None
            return PackageInfo(kind="apks", apks=valid, skipped_standalones=skipped)
    except Exception:  # noqa: BLE001
        return None


def class_to_dotted(desc: str) -> str:
    return desc[1:-1].replace("/", ".") if desc.startswith("L") and desc.endswith(";") else desc


def dex_strings(raw: bytes) -> list[str]:
    def uleb(b, o):
        r = s = 0
        while True:
            x = b[o]
            o += 1
            r |= (x & 0x7F) << s
            s += 7
            if x < 0x80:
                return r, o
    out = []
    try:
        n, off = struct.unpack_from("<II", raw, 0x38)
        for i in range(n):
            so = struct.unpack_from("<I", raw, off + 4 * i)[0]
            _, o = uleb(raw, so)
            e = raw.index(b"\0", o)
            out.append(raw[o:e].decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        pass
    return out


def is_noise_string(s: str) -> bool:
    """Scarta descrittori di tipo, firme di metodo, nomi di variabili e metadati Kotlin."""
    if not s.strip():
        return True
    if s[0] in "[(" or s.startswith("$") or s.startswith("L") and s.endswith(";"):
        return True
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*(\\[0-9]+)*", s):
        return True
    if re.fullmatch(r"[VZBSCIJFDL]+", s):
        return True
    return False


# ------------------------------------------------------------------ motore
class Decompiler:
    def __init__(self, apk_path: str, out_dir: str, options: Options,
                 progress: ProgressCb, log: LogCb, cancel: threading.Event):
        self.apk_path = Path(apk_path)
        self.out = Path(out_dir)
        self.opt = options
        self.progress = progress
        self.log = log
        self.cancel = cancel

    def _check(self):
        if self.cancel.is_set():
            raise Cancelled()

    def run(self) -> Result:
        from loguru import logger
        logger.remove()   # androguard è molto verboso

        t0 = time.time()
        res = Result(self.out)
        self.out.mkdir(parents=True, exist_ok=True)

        info = inspect_package(str(self.apk_path))
        if info is None:
            raise ValueError("Il file selezionato non è un file APK o APKS valido.")

        is_apks = info.kind == "apks"
        res.is_apks = is_apks

        tmp_ctx = tempfile.TemporaryDirectory(prefix="apkdecomp_") if is_apks else None
        try:
            tmp_dir = Path(tmp_ctx.name) if tmp_ctx is not None else None
            units = self._load_units(info, tmp_dir, res)
            res.apks_count = len(units)
            base_unit = units[0]
            base_apk = base_unit.apk

            res.package = base_apk.get_package() or ""
            res.app_name = self._safe(base_apk.get_app_name) or ""
            self.log(f"Package: {res.package}  •  Nome: {res.app_name}")
            self._check()

            # Manifest
            self.progress(0.06, "Decodifica del manifest…")
            self._decode_manifests(units, res)
            self._check()

            # File grezzi
            if self.opt.copy_raw:
                self.progress(0.09, "Estrazione dei file originali…")
                self._extract_raw(units, is_apks)
            self._check()

            # Risorse
            if self.opt.decode_resources:
                self.progress(0.13, "Decodifica delle risorse…")
                self._decode_resources(units, is_apks, res)
            self._check()

            # Codice
            app_prefixes = self._app_prefixes(units)
            self.log("Package del codice dell'app: " + (", ".join(sorted(app_prefixes)) or "(non determinati)"))
            dex_items: list[tuple[_ApkUnit, str]] = []
            for u in units:
                u_dex = sorted(
                    (n for n in u.apk.get_files() if re.fullmatch(r"classes\d*\.dex", n)),
                    key=lambda n: int(re.sub(r"\D", "", n) or 1),
                )
                for n in u_dex:
                    dex_items.append((u, n))
            self.log(f"File dex: {len(dex_items)}")

            lib_counter: Counter = Counter()
            all_strings: set[str] = set()
            app_strings: set[str] = set()
            selected: list[tuple[_ApkUnit, str]] = []
            for i, (u, name) in enumerate(dex_items):
                self._check()
                raw = u.apk.get_file(name)
                strs = dex_strings(raw)
                for s in strs:
                    if s.startswith("L") and s.endswith(";") and "/" in s:
                        dotted = class_to_dotted(s)
                        for k in KNOWN_LIBRARIES:
                            if dotted.startswith(k + "."):
                                lib_counter[KNOWN_LIBRARIES[k]] += 1
                has_app = any(("L" + p.replace(".", "/") + "/").encode() in raw for p in app_prefixes)
                if self.opt.scope_all_code or has_app:
                    selected.append((u, name))
                if self.opt.extract_strings:
                    all_strings.update(strs)
                    if has_app:
                        app_strings.update(strs)
                label = self._dex_label(u, name, is_apks)
                self.progress(0.16 + 0.1 * (i + 1) / max(len(dex_items), 1), f"Lettura {label}…")

            self._decompile(selected, app_prefixes, res)
            self._check()

            urls: set[str] = set()
            if self.opt.extract_strings:
                self.progress(0.95, "Salvataggio delle stringhe…")
                for s in all_strings:
                    urls.update(m.group(0).rstrip(").,;") for m in URL_RE.finditer(s))
                app_clean = sorted(s for s in app_strings if not is_noise_string(s))
                _write(self.out / "strings" / "app_strings.txt", "\n".join(app_clean))
                _write(self.out / "strings" / "all_strings.txt", "\n".join(sorted(all_strings)))
                _write(self.out / "strings" / "urls.txt", "\n".join(sorted(urls)))
                self.log(f"Stringhe: {len(app_clean)} dell'app, {len(all_strings)} totali, {len(urls)} URL")

            res.seconds = time.time() - t0
            dex_labels = [self._dex_label(u, n, is_apks) for u, n in dex_items]
            sel_labels = [self._dex_label(u, n, is_apks) for u, n in selected]
            res.report_path = self._report(units, is_apks, res, app_prefixes, lib_counter, urls, dex_labels, sel_labels)
            self.progress(1.0, "Completato")
            self.log(f"✔ Completato in {res.seconds:.1f} s — {res.classes_ok} classi decompilate"
                     + (f", {res.classes_failed} con errori" if res.classes_failed else ""))
            return res
        finally:
            if tmp_ctx is not None:
                tmp_ctx.cleanup()

    # -------------------------------------------------------------- parti
    @staticmethod
    def _safe(fn, default=None):
        try:
            return fn()
        except Exception:  # noqa: BLE001
            return default

    @staticmethod
    def _dex_label(u: _ApkUnit, name: str, is_apks: bool) -> str:
        return f"{u.folder_name}/{name}" if is_apks else name

    def _load_units(self, info: PackageInfo, tmp_dir: Path | None, res: Result) -> list[_ApkUnit]:
        from androguard.core.apk import APK

        if info.kind == "apk":
            self.progress(0.02, "Lettura dell'APK…")
            self.log(f"APK: {self.apk_path}")
            apk = APK(str(self.apk_path))
            return [_ApkUnit(
                entry_name=self.apk_path.name,
                folder_name=_safe_part(self.apk_path.stem),
                path=self.apk_path,
                apk=apk,
                size=self.apk_path.stat().st_size,
                is_base=True,
            )]

        assert tmp_dir is not None
        self.progress(0.01, "Estrazione degli APK dall'archivio APKS…")
        self.log(f"APKS: {self.apk_path} ({len(info.apks)} APK)")
        if info.skipped_standalones:
            self.log(f"Archivio bundletool: ignorati {info.skipped_standalones} APK in standalones/ (presenti splits/)")

        folder_map = _unique_folder_names(info.apks)
        units: list[_ApkUnit] = []
        total = max(len(info.apks), 1)
        with zipfile.ZipFile(self.apk_path) as z:
            for idx, entry in enumerate(info.apks):
                self._check()
                tmp_apk = tmp_dir / f"{idx:03d}_{_safe_part(Path(entry.replace(chr(92), '/')).name)}"
                try:
                    with z.open(entry) as src, open(_long(tmp_apk), "wb") as dst:
                        shutil.copyfileobj(src, dst, length=1024 * 1024)
                    apk = APK(str(tmp_apk))
                    if not apk.is_valid_APK():
                        raise ValueError("AndroidManifest.xml mancante o non valido")
                    split_name = self._safe(lambda a=apk: a.get_attribute_value("manifest", "split"), "") or ""
                    units.append(_ApkUnit(
                        entry_name=entry,
                        folder_name=folder_map[entry],
                        path=tmp_apk,
                        apk=apk,
                        size=tmp_apk.stat().st_size,
                        split_name=split_name,
                    ))
                except Exception as e:  # noqa: BLE001
                    res.errors.append(f"{entry}: {e}")
                    self.log(f"⚠ {entry}: {e}")
                self.progress(0.01 + 0.04 * (idx + 1) / total, f"Lettura {Path(entry).name}…")

        if not units:
            raise ValueError("Nessun APK valido trovato nell'archivio APKS.")

        def _base_rank(u: _ApkUnit):
            fname = Path(u.entry_name.replace("\\", "/")).name.lower()
            is_split = 1 if u.split_name else 0
            if fname in ("base.apk", "base-master.apk") or fname.startswith("base-master"):
                name_rank = 0
            elif fname == "universal.apk":
                name_rank = 1
            elif "base" in fname or "master" in fname:
                name_rank = 2
            else:
                name_rank = 3
            has_dex = 0 if any(re.fullmatch(r"classes\d*\.dex", f) for f in u.apk.get_files()) else 1
            return (is_split, name_rank, has_dex, -u.size)

        base_unit = min(units, key=_base_rank)
        base_unit.is_base = True
        others = sorted((u for u in units if u is not base_unit), key=lambda u: u.entry_name.lower())
        ordered = [base_unit, *others]
        self.log(f"APK principale: {base_unit.entry_name}"
                 + (f" (+ {len(others)} split)" if others else ""))
        return ordered

    def _decode_manifests(self, units: list[_ApkUnit], res: Result):
        base_unit = units[0]
        try:
            xml = base_unit.apk.get_android_manifest_axml().get_xml()
            _write(self.out / "AndroidManifest.xml", xml if isinstance(xml, bytes) else xml.encode())
        except Exception as e:  # noqa: BLE001
            res.errors.append(f"Manifest: {e}")
            self.log(f"⚠ Manifest non decodificabile: {e}")

        for u in units[1:]:
            self._check()
            try:
                axml = u.apk.get_android_manifest_axml()
                if axml is None:
                    continue
                xml = axml.get_xml()
                _write(self.out / "manifests" / f"{u.folder_name}.xml",
                       xml if isinstance(xml, bytes) else xml.encode())
            except Exception as e:  # noqa: BLE001
                res.errors.append(f"Manifest ({u.entry_name}): {e}")
                self.log(f"⚠ Manifest {u.entry_name} non decodificabile: {e}")

    def _extract_zip_to(self, zip_path: Path, dest: Path, skip_apks: bool = False) -> int:
        count = 0
        with zipfile.ZipFile(zip_path) as z:
            names = z.namelist()
            for i, n in enumerate(names):
                if i % 200 == 0:
                    self._check()
                if _is_ignored_zip_entry(n):
                    continue
                if skip_apks and n.lower().endswith(".apk"):
                    continue
                parts = [p for p in n.replace("\\", "/").split("/") if p not in ("", ".", "..")]
                if not parts:
                    continue
                try:
                    _write(dest.joinpath(*[_safe_part(p) for p in parts]), z.read(n))
                    count += 1
                except Exception as e:  # noqa: BLE001
                    self.log(f"⚠ {n}: {e}")
        return count

    def _extract_raw(self, units: list[_ApkUnit], is_apks: bool):
        base = self.out / "raw"
        if not is_apks:
            n = self._extract_zip_to(self.apk_path, base)
            self.log(f"File originali estratti: {n}")
            return

        total = self._extract_zip_to(self.apk_path, base, skip_apks=True)
        for u in units:
            self._check()
            total += self._extract_zip_to(u.path, base / u.folder_name)
        self.log(f"File originali estratti: {total} (da {len(units)} APK)")

    def _decode_apk_resources(self, apk, target_dir: Path, res: Result,
                              label: str = "", skip_empty_strings: bool = False) -> int:
        from androguard.core.axml import AXMLPrinter
        prefix = f"[{label}] " if label else ""
        try:
            arsc = apk.get_android_resources()
            if arsc is not None:
                for pkg in arsc.get_packages_names():
                    locales = self._safe(lambda p=pkg: arsc.get_locales(p), None) or ["\x00\x00"]
                    for loc in locales:
                        try:
                            xml = arsc.get_string_resources(pkg, loc)
                            is_default = loc in ("", "\x00\x00")
                            has_entries = b"<string " in xml
                            if not is_default and not has_entries:
                                continue
                            if is_default and skip_empty_strings and not has_entries:
                                continue
                            if is_default:
                                values_dir = "values"
                            else:
                                clean_loc = _safe_part(loc.replace("\x00", "").strip())
                                values_dir = f"values-{clean_loc}" if clean_loc else "values"
                            _write(target_dir / _safe_part(pkg) / values_dir / "strings.xml", xml)
                        except Exception as e:  # noqa: BLE001
                            self.log(f"⚠ {prefix}strings.xml ({pkg}, {loc!r}): {e}")
        except Exception as e:  # noqa: BLE001
            res.errors.append(f"{prefix}resources.arsc: {e}")
            self.log(f"⚠ {prefix}resources.arsc: {e}")
        n = 0
        for name in apk.get_files():
            if not (name.startswith("res/") and name.endswith(".xml")):
                continue
            self._check()
            try:
                data = apk.get_file(name)
                if data[:4] == b"\x03\x00\x08\x00":       # XML binario Android
                    data = AXMLPrinter(data).get_xml()
                parts = [_safe_part(p) for p in name.split("/") if p not in ("", ".", "..")]
                _write(target_dir.joinpath(*parts), data)
                n += 1
            except Exception as e:  # noqa: BLE001
                self.log(f"⚠ {prefix}{name}: {e}")
        return n

    def _decode_resources(self, units: list[_ApkUnit], is_apks: bool, res: Result):
        base = self.out / "resources"
        total = self._decode_apk_resources(units[0].apk, base, res,
                                           label=units[0].entry_name if is_apks else "",
                                           skip_empty_strings=False)
        for u in units[1:]:
            self._check()
            total += self._decode_apk_resources(u.apk, base / "splits" / u.folder_name, res,
                                                label=u.entry_name, skip_empty_strings=True)
        self.log(f"Risorse XML decodificate: {total}")

    def _app_prefixes(self, units: list[_ApkUnit]) -> set[str]:
        base_pkg = units[0].apk.get_package() or ""
        prefixes = set()
        for u in units:
            apk = u.apk
            names = []
            for getter in (apk.get_activities, apk.get_services, apk.get_receivers, apk.get_providers):
                names += self._safe(getter, []) or []
            app_cls = self._safe(lambda a=apk: a.get_attribute_value("application", "name"))
            if app_cls:
                names.append(app_cls)
            pkg = apk.get_package() or base_pkg
            for n in names:
                if n.startswith("."):
                    n = pkg + n
                if n.startswith(LIBRARY_PREFIXES) or "." not in n:
                    continue
                segs = n.split(".")[:-1]
                prefixes.add(".".join(segs[:2]) if len(segs) >= 2 else segs[0])
            if pkg and not pkg.startswith(LIBRARY_PREFIXES):
                segs = pkg.split(".")
                prefixes.add(".".join(segs[:3]) if len(segs) >= 3 else pkg)
        return prefixes

    def _decompile(self, selected: list[tuple[_ApkUnit, str]], app_prefixes: set[str], res: Result):
        from androguard.core.analysis.analysis import Analysis
        from androguard.core.dex import DEX
        from androguard.decompiler.decompile import DvClass

        if not selected:
            self.log("Nessun dex selezionato per la decompilazione.")
            return
        self.progress(0.27, "Analisi del bytecode…")
        dx = Analysis()
        dexes = []
        for u, name in selected:
            self._check()
            d = DEX(u.apk.get_file(name))
            dx.add(d)
            dexes.append(d)
        targets = []
        seen_classes: set[str] = set()
        for d in dexes:
            for c in d.get_classes():
                desc = c.get_name()
                if desc in seen_classes:
                    continue
                dotted = class_to_dotted(desc)
                if self.opt.scope_all_code or any(dotted.startswith(p + ".") for p in app_prefixes):
                    seen_classes.add(desc)
                    targets.append(c)
        total = len(targets)
        self.log(f"Classi da decompilare: {total}")
        src = self.out / "sources"
        failed_log = []
        for i, c in enumerate(targets):
            self._check()
            desc = c.get_name()
            parts = [_safe_part(p) for p in desc[1:-1].split("/")]
            path = src.joinpath(*parts[:-1], parts[-1] + ".java")
            try:
                dv = DvClass(c, dx)
                dv.process()
                _write(path, dv.get_source())
                res.classes_ok += 1
            except Exception as e:  # noqa: BLE001
                res.classes_failed += 1
                failed_log.append(f"{class_to_dotted(desc)}: {type(e).__name__}: {e}")
                _write(path, f"// Decompilazione non riuscita: {type(e).__name__}: {e}\n")
            if i % 5 == 0 or i == total - 1:
                self.progress(0.28 + 0.65 * (i + 1) / max(total, 1),
                              f"Decompilazione {i + 1}/{total}: {class_to_dotted(desc)}")
        if failed_log:
            _write(self.out / "decompile_errors.txt", "\n".join(failed_log))
            self.log(f"⚠ {len(failed_log)} classi con errori (vedi decompile_errors.txt)")

    def _report(self, units: list[_ApkUnit], is_apks: bool, res: Result, prefixes,
                libs: Counter, urls, dex_labels, sel_labels) -> Path:
        g = self._safe
        apk = units[0].apk
        perms = sorted({p for u in units for p in (g(u.apk.get_permissions, []) or [])})
        L = [f"# Report di decompilazione — {res.app_name or self.apk_path.name}", ""]
        L += ["| Voce | Valore |", "|---|---|",
              f"| File | `{self.apk_path.name}` ({self.apk_path.stat().st_size / 1048576:.1f} MB) |"]
        if is_apks:
            L += [f"| Formato | Archivio APKS ({len(units)} APK) |",
                  f"| APK principale | `{units[0].entry_name}` |"]
        L += [f"| Nome app | {res.app_name} |",
              f"| Package | `{res.package}` |",
              f"| Versione | {g(apk.get_androidversion_name)} (code {g(apk.get_androidversion_code)}) |",
              f"| minSdk / targetSdk | {g(apk.get_min_sdk_version)} / {g(apk.get_target_sdk_version)} |",
              f"| Activity principale | `{g(apk.get_main_activity)}` |",
              f"| Package del codice dell'app | {', '.join(f'`{p}`' for p in sorted(prefixes)) or '-'} |",
              f"| File dex | {len(dex_labels)} (decompilati: {', '.join(sel_labels) or '-'}) |",
              f"| Classi decompilate | {res.classes_ok} (errori: {res.classes_failed}) |",
              f"| Tempo | {res.seconds:.1f} s |", ""]

        sig = []
        for u in units:
            sig = g(lambda a=u.apk: [c.sha256_fingerprint.replace(" ", ":") for c in a.get_certificates()], []) or []
            if sig:
                break
        if sig:
            L += [f"**Firma (SHA-256):** `{sig[0]}`", ""]

        if is_apks:
            L += ["## APK nell'archivio", "",
                  "| APK | Ruolo | Dimensione | DEX | Librerie `.so` |",
                  "|---|---|---:|---:|---:|"]
            for u in units:
                files = u.apk.get_files()
                n_dex = sum(1 for f in files if re.fullmatch(r"classes\d*\.dex", f))
                n_so = sum(1 for f in files if f.startswith("lib/") and f.endswith(".so"))
                role = "Principale" if u.is_base else (f"Split (`{u.split_name}`)" if u.split_name else "Split")
                L.append(f"| `{u.entry_name}` | {role} | {u.size / 1048576:.1f} MB | {n_dex} | {n_so} |")
            L.append("")

        L += ["## Permessi", ""] + [f"- `{p}`" for p in perms] + [""]
        for title, method in (("Activity", "get_activities"), ("Service", "get_services"),
                              ("Receiver", "get_receivers"), ("Provider", "get_providers")):
            seen_items: list[str] = []
            seen_set: set[str] = set()
            for u in units:
                for x in (g(getattr(u.apk, method), []) or []):
                    if x not in seen_set:
                        seen_set.add(x)
                        seen_items.append(x)
            if seen_items:
                L += [f"## {title}", ""] + [f"- `{x}`" for x in seen_items] + [""]
        if libs:
            L += ["## Librerie rilevate", ""] + [f"- {k}" for k, _ in libs.most_common()] + [""]
        native = sorted({n.split("/")[-1] for u in units for n in u.apk.get_files()
                         if n.startswith("lib/") and n.endswith(".so")})
        if native:
            L += ["## Librerie native", ""] + [f"- `{n}`" for n in native] + [""]
        if urls:
            shown = sorted(urls)[:80]
            L += ["## URL trovati", ""] + [f"- {u}" for u in shown]
            if len(urls) > 80:
                L.append(f"- … altri {len(urls) - 80} in `strings/urls.txt`")
            L.append("")
        L += ["## Contenuto della cartella", "",
              "- `AndroidManifest.xml` — manifest decodificato"]
        if is_apks and len(units) > 1:
            L.append("- `manifests/` — manifest decodificati degli split APK")
        L += ["- `sources/` — codice Java ricostruito (Kotlin compilato appare come Java)",
              "- `resources/` — `strings.xml` e XML di layout/risorse decodificati",
              "- `strings/app_strings.txt` — testi, URL, regex e messaggi del codice dell'app",
              "- `strings/all_strings.txt` — tutte le stringhe di tutti i dex",
              "- `raw/` — file originali (immagini, asset, librerie native, dex)", ""]
        if res.errors:
            L += ["## Avvisi", ""] + [f"- {e}" for e in res.errors] + [""]
        p = self.out / "REPORT.md"
        _write(p, "\n".join(str(x) for x in L))
        return p
