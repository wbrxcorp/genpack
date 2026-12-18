#!/usr/bin/python3
# -*- coding: utf-8 -*-
import os,logging,io,tarfile,subprocess,re,json,argparse,json,time,fcntl,struct,errno
from pathlib import Path
from typing import Optional, Literal

import fcntl  # Linux/Unix 専用

import json5 # dev-python/json5
import requests # dev-python/requests

DEFAULT_LOWER_SIZE_IN_GIB = 128  # Default max size of lower image in GiB
DEFAULT_UPPER_SIZE_IN_GIB = 20  # Default max size of upper image in GiB

# What genpack reads out of the artifact directory as build input. This is the
# authoritative list: adding or renaming a directory here reaches `genpack
# archive`, the lower staleness check and the commit-id dirty check at once.
# Everything else in the artifact directory (work/, built images, editor state)
# is not input. See docs/subdirectories.md for what each one does.
# The phase split matters: files/ lands in the upper layer only, so a change to
# it does not invalidate an already built lower layer.
BUILD_INPUT_DIRS_LOWER = ("savedconfig", "patches", "kernel", "env", "overlay")
BUILD_INPUT_DIRS_UPPER = ("files",)
BUILD_INPUT_DIRS = BUILD_INPUT_DIRS_LOWER + BUILD_INPUT_DIRS_UPPER
GENPACK_JSON_FILES = ("genpack.json5", "genpack.json")

# Map terminal types that nspawn containers don't have terminfo for to compatible alternatives.
TERM_COMPAT_MAP = {
    "xterm-ghostty": "xterm-256color",
}
_term = os.environ.get("TERM", "")
if _term in TERM_COMPAT_MAP:
    os.environ["TERM"] = TERM_COMPAT_MAP[_term]

debug = False  # Set to True to enable debug output
host_arch = os.uname().machine
arch = host_arch  # overridden by --arch when cross building

# ELF e_machine values of the supported target architectures
ELF_MACHINE = {
    "x86_64": 0x3e,
    "i686": 0x03,
    "aarch64": 0xb7,
    "riscv64": 0xf3,
}

work_root = "work"
work_dir = os.path.join(work_root, arch)

cache_root = os.path.join(os.path.expanduser("~"), ".cache/genpack")
cache_arch_dir = os.path.join(cache_root, arch)
binpkgs_dir = os.path.join(cache_arch_dir, "binpkgs")
download_dir = os.path.join(cache_root, "download")
cache_overlay_dir = os.path.join(cache_root, "overlay")

base_url = "https://distfiles.gentoo.org/"
user_agent = "genpack/0.1"
overlay_override = None
independent_binpkgs = False
deep_depclean = False
parallel = False
makeopts = None
genpack_json = None
genpack_json_time = None

container_name = "genpack-%d" % os.getpid()

class Variant:
    def __init__(self, name):
        self.name = name
        self.lower_image = os.path.join(work_dir, "lower.img") if self.name is None else os.path.join(work_dir, "lower-%s.img" % self.name)
        self.lower_done = os.path.join(work_dir, "lower.done") if self.name is None else os.path.join(work_dir, "lower-%s.done" % self.name)
        # marker present while a freshly extracted lower image has not yet
        # completed a full build; gates the automatic circular-dep breaker
        self.lower_fresh = os.path.join(work_dir, "lower.fresh") if self.name is None else os.path.join(work_dir, "lower-%s.fresh" % self.name)
        self.upper_image = os.path.join(work_dir, "upper.img") if self.name is None else os.path.join(work_dir, "upper-%s.img" % self.name)

LockMode = Literal["shared", "exclusive"]

class DirectoryLock:
    """
    ディレクトリを共有/排他でロックするコンテキストマネージャ。
    Linux 前提。ロックは 'dir/.dirlock' (既定) に flock をかける。
    """
    def __init__(
        self,
        directory: os.PathLike | str,
        *,
        mode: LockMode = "exclusive",
        lock_filename: str = ".dirlock",
        timeout: Optional[float] = None,
        poll_interval: float = 0.1,
    ) -> None:
        self.dir = Path(directory)
        self.mode = mode
        self.lock_path = self.dir / lock_filename
        self.timeout = timeout
        self.poll_interval = poll_interval
        self._fd: Optional[int] = None
        self._locked = False

    def acquire(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        # 読み取り/書き込みどちらでも開けるように 'a+' を利用（ファイルを必ず作成）
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o644)
        self._fd = fd

        flag = fcntl.LOCK_EX if self.mode == "exclusive" else fcntl.LOCK_SH

        if self.timeout is None:
            # ブロッキングで待つ
            fcntl.flock(fd, flag)
            self._locked = True
            return

        # タイムアウトあり: ノンブロッキングでリトライ
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                fcntl.flock(fd, flag | fcntl.LOCK_NB)
                self._locked = True
                return
            except OSError as e:
                if e.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timeout while acquiring {self.mode} lock on {self.lock_path}"
                        ) from None
                    time.sleep(self.poll_interval)
                else:
                    raise

    def release(self) -> None:
        if self._locked and self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None
                self._locked = False

    # with 構文
    def __enter__(self) -> "DirectoryLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()

def find_binfmt_interpreter(target_arch, binfmt_dir="/proc/sys/fs/binfmt_misc"):
    """Find an enabled binfmt_misc entry whose ELF magic matches target_arch.
    Returns (interpreter, flags) or None."""
    elf_machine = ELF_MACHINE[target_arch]
    if not os.path.isdir(binfmt_dir): return None
    for name in os.listdir(binfmt_dir):
        if name in ("register", "status"): continue
        try:
            with open(os.path.join(binfmt_dir, name)) as f:
                lines = f.read().splitlines()
        except OSError:
            continue
        if not lines or lines[0] != "enabled": continue
        entry = {}
        for line in lines[1:]:
            key, _, value = line.partition(" ")
            entry[key.rstrip(":")] = value.strip()
        magic = entry.get("magic", "")
        # ELF magic, e_machine is little-endian at byte offset 18-19
        if not magic.startswith("7f454c46") or len(magic) < 40: continue
        if int(magic[36:38], 16) | (int(magic[38:40], 16) << 8) != elf_machine: continue
        return (entry.get("interpreter", "(unknown)"), entry.get("flags", ""))
    return None

def is_emulated_build():
    """True when target-arch binaries require qemu-user emulation on this host."""
    if arch == host_arch: return False
    if (host_arch, arch) == ("x86_64", "i686"): return False  # natively executable
    return True

def check_cross_arch_executability():
    """When cross building, ensure target-arch binaries are transparently
    executable on the host via a qemu-user binfmt_misc registration."""
    if not is_emulated_build(): return
    found = find_binfmt_interpreter(arch)
    if found is None:
        raise RuntimeError(
            f"Cross building for {arch} requires a binfmt_misc registration of static qemu-user. "
            f"Install qemu with static user-mode emulation for {arch} and register it "
            "with the 'F' (fix-binary) flag (e.g. via systemd-binfmt).")
    interpreter, flags = found
    if "F" not in flags:
        raise RuntimeError(
            f"binfmt_misc interpreter {interpreter} for {arch} is registered without the 'F' (fix-binary) flag. "
            "systemd-nspawn requires fix-binary so the interpreter works inside the container; "
            "re-register it with the 'F' flag.")
    logging.info(f"{arch} binaries will run via {interpreter} (binfmt flags: {flags})")

def url_readlines(url):
    """Read lines from a URL."""
    logging.debug(f"Reading lines from URL: {url}")
    headers = {'User-Agent': user_agent}
    response = requests.get(url, headers=headers)
    response.raise_for_status()  # Raise an error for bad responses
    lines = response.text.splitlines()
    logging.debug(f"Read {len(lines)} lines from {url}")
    return lines

def get_latest_stage3_tarball_url(stage3_variant = "systemd"):
    _arch = arch
    _arch2 = arch
    if _arch == "x86_64": _arch = _arch2 = "amd64"
    elif _arch == "i686": _arch = "x86"
    elif _arch == "aarch64": _arch = _arch2 = "arm64"
    elif _arch == "riscv64":
        _arch = "riscv"
        _arch2 = "rv64_lp64d"
    current_status = None
    for line in url_readlines(base_url + "releases/" + _arch + "/autobuilds/latest-stage3-" + _arch2 + "-%s.txt" % (stage3_variant,)):
        if current_status is None:
            if line == "-----BEGIN PGP SIGNED MESSAGE-----": current_status = "header"
            continue
        elif current_status == "header":
            if line == "": current_status = "body"
            continue
        elif current_status == "body":
            if line == "-----BEGIN PGP SIGNATURE-----": break
            line = re.sub(r'#.*$', "", line.strip())
            if line == "": continue
            #else
            splitted = line.split(" ")
            if len(splitted) < 2: continue
            #else
            return base_url + "releases/" + _arch + "/autobuilds/" + splitted[0]
    #else
    raise Exception("No stage3 tarball (arch=%s,stage3_variant=%s) found", arch, stage3_variant)

def get_latest_portage_tarball_url():
    return base_url + "snapshots/portage-latest.tar.xz"

def get_latest_overlay_tarball_url():
    return "https://github.com/wbrxcorp/genpack-overlay/archive/refs/heads/main.tar.gz"

def headers_to_info(headers):
    return f"Last-Modified:{headers.get('Last-Modified', '')} ETag:{headers.get('ETag', '')} Content-Length:{headers.get('Content-Length', '')}"

def get_headers(url):
    """Get the headers of a URL."""
    logging.debug(f"Getting headers for URL: {url}")
    headers = {'User-Agent': user_agent}
    response = requests.head(url, headers=headers, allow_redirects=True)
    response.raise_for_status()  # Raise an error for bad responses
    logging.debug(f"Headers for {url}: {response.headers}")
    return response.headers

def download(url, dest):
    headers = {'User-Agent': user_agent}
    response = requests.get(url, stream=True, headers=headers)
    response.raise_for_status()  # Raise an error for bad responses

    with open(dest, 'wb') as f:
        for chunk in response.iter_content(chunk_size=8192):
            f.write(chunk)
    logging.info(f"Downloaded {url} to {dest}")
    return response.headers

def setup_lower_image(lower_image, stage3_tarball, portage_tarball, overlay_tarball):
    # create image file
    lower_size_in_gib = genpack_json.get("lower-layer-capacity", DEFAULT_LOWER_SIZE_IN_GIB)
    logging.info(f"Creating image file at {lower_image} with size {lower_size_in_gib} GiB.")
    with open(lower_image, "wb") as f:
        f.seek(lower_size_in_gib * 1024 * 1024 * 1024 - 1)
        f.write(b'\x00')
    try:
        logging.info(f"Formatting filesystem on {lower_image}")
        subprocess.run(['mkfs.ext4', '-O', '^has_journal', lower_image], check=True)
        logging.info("Filesystem formatted successfully.")
        logging.info("Extracting stage3 to lower image...")
        subprocess.run(["genpack-helper", "stage3", lower_image, stage3_tarball], check=True)
        logging.info("Extracting portage to lower image...")
        subprocess.run(["genpack-helper", "nspawn", lower_image, "mkdir", "-p", "/var/db/repos/gentoo"], check=True)
        with open(portage_tarball, "rb") as f:
            subprocess.run(["genpack-helper", "nspawn", "--console=pipe", lower_image, "tar", "Jxpf", "-", "-C", "/var/db/repos/gentoo", "--strip-components=1"],
                                stdin=f, check=True)
        logging.info("Portage extracted successfully.")
        logging.info("Extracting overlay to lower image...")
        subprocess.run(["genpack-helper", "nspawn", lower_image, "mkdir", "-p", "/var/db/repos/genpack-overlay"], check=True)
        with open(overlay_tarball, "rb") as f:
            subprocess.run(["genpack-helper", "nspawn", "--console=pipe", lower_image, "tar", "xzf", "-", "-C", "/var/db/repos/genpack-overlay", "--strip-components=1"],
                                stdin=f, check=True)
        script = f"""set -e
echo "Creating repos.conf for genpack-overlay"
mkdir -p /etc/portage/repos.conf
echo -e '[genpack-overlay]\nlocation=/var/db/repos/genpack-overlay' > /etc/portage/repos.conf/genpack-overlay.conf
#sync # somehow genpack-overlay.conf vanishes without this sync
"""
        subprocess.run(["genpack-helper", "nspawn", "--console=pipe", lower_image, "sh"], input=script, text=True, check=True, stdout=subprocess.PIPE)
        logging.info("Overlay extracted successfully.")

        # workaround for https://bugs.gentoo.org/734000
        subprocess.run(["genpack-helper", "nspawn", lower_image, "chown", "portage", "/var/cache/distfiles"], check=True)
        subprocess.run(["genpack-helper", "nspawn", lower_image, "chmod", "g+w", "/var/cache/distfiles"], check=True)
    except Exception as e:
        logging.error(f"Error setting up lower image: {e}")
        os.remove(lower_image)  # Clean up the image
        raise

def replace_portage(lower_image, portage_tarball):
    logging.info(f"Replacing portage in lower image: {lower_image}")
    #portage_dir = os.path.join(mount_point, "var/db/repos/gentoo")
    script = """[ -d /var/db/repos/gentoo ] && echo "Renaming existing portage directory" && mv /var/db/repos/gentoo /var/db/repos/gentoo.old-$(date +%Y%m%d-%H%M%S) && mkdir /var/db/repos/gentoo || true"""
    subprocess.run(["genpack-helper", "nspawn", "--console=pipe", lower_image, "sh"], input=script, text=True, check=True)
    with open(portage_tarball, "rb") as f:
        subprocess.run(["genpack-helper", "nspawn", "--console=pipe", lower_image, "tar", "Jxpf", "-", "-C", "/var/db/repos/gentoo", "--strip-components=1"], stdin=f, text=False, check=True)
    logging.info("Portage replaced successfully.")

def replace_overlay(lower_image, overlay_tarball):
    logging.info(f"Replacing genpack-overlay in lower image: {lower_image}")
    script = """[ -d /var/db/repos/genpack-overlay ] && echo "Renaming existing genpack-overlay directory" && mv /var/db/repos/genpack-overlay /var/db/repos/genpack-overlay.old-$(date +%Y%m%d-%H%M%S) && mkdir /var/db/repos/genpack-overlay || true"""
    subprocess.run(["genpack-helper", "nspawn", "--console=pipe", lower_image, "sh"], input=script, text=True, check=True)
    with open(overlay_tarball, "rb") as f:
        subprocess.run(["genpack-helper", "nspawn", "--console=pipe", lower_image, "tar", "xzf", "-", "-C", "/var/db/repos/genpack-overlay", "--strip-components=1"], stdin=f, text=False, check=True)
    logging.info("Genpack overlay replaced successfully.")

def apply_portage_sets_and_flags(lower_image, runtime_packages, buildtime_packages, accept_keywords, use, license, mask, env):
    if accept_keywords is None: accept_keywords = {}
    if use is None: use = {}
    if license is None: license = {}
    if mask is None: mask = []
    if buildtime_packages is None: buildtime_packages = []
    if env is None: env = {}

    files = {}

    if not isinstance(runtime_packages, list):
        raise ValueError("runtime_packages must be a list")
    #else

    files["etc/portage/sets/genpack-runtime"] = "\n".join(runtime_packages)

    if not isinstance(buildtime_packages, list):
        raise ValueError("buildtime_packages must be a list or None")
    #else
    files["etc/portage/sets/genpack-buildtime"] = "\n".join(buildtime_packages)

    if not isinstance(accept_keywords, dict):
        raise ValueError("accept_keywords must be a dictionary")

    accept_keywords_content = ""
    for k, v in accept_keywords.items():
        if v is None:
            accept_keywords_content += f"{k}\n"
        elif isinstance(v, list):
            accept_keywords_content += f"{k} {' '.join(v)}\n"
        else:
            accept_keywords_content += f"{k} {v}\n"
    files["etc/portage/package.accept_keywords/genpack"] = accept_keywords_content

    if not isinstance(use, dict):
        raise ValueError("use must be a dictionary")
    use_content = ""
    for k, v in use.items():
        if v is None:
            use_content += f"{k}\n"
        elif isinstance(v, list):
            use_content += f"{k} {' '.join(v)}\n"
        else:
            use_content += f"{k} {v}\n"
    files["etc/portage/package.use/genpack"] = use_content

    if not isinstance(license, dict):
        raise ValueError("license must be a dictionary")
    license_content = ""
    for k, v in license.items():
        if v is None:
            license_content += f"{k}\n"
        elif isinstance(v, list):
            license_content += f"{k} {' '.join(v)}\n"
        else:
            license_content += f"{k} {v}\n"
    files["etc/portage/package.license/genpack"] = license_content

    if not isinstance(mask, list):
        raise ValueError("mask must be a list")
    files["etc/portage/package.mask/genpack"] = "\n".join(mask)

    if not isinstance(env, dict):
        raise ValueError("env must be a dictionary")
    env_content = ""
    for k, v in env.items():
        if v is None:
            env_content += f"{k}\n"
        elif isinstance(v, list):
            env_content += f"{k} {' '.join(v)}\n"
        else:
            env_content += f"{k} {v}\n"
    files["etc/portage/package.env"] = env_content

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode='w') as tar:
        for path, content in files.items():
            info = tarfile.TarInfo(name=path)
            if isinstance(content, str):
                content = content.encode('utf-8')
            info.size = len(content)
            tar.addfile(tarinfo=info, fileobj=io.BytesIO(content))
    
    subprocess.run(["genpack-helper", "nspawn", "--console=pipe", lower_image, "tar", "xf", "-"], input=tar_buf.getvalue(), check=True, text=False)

    # apply savedconfig
    if os.path.isdir("savedconfig"):
        logging.info(f"Installing savedconfig...")
        subprocess.run(["genpack-helper", "nspawn", lower_image, 'rsync', '-rlptD', "--delete", "/mnt/host/savedconfig", "/etc/portage"], check=True)
    else:
        script = """[ -d /etc/portage/savedconfig ] && echo "Removing existing savedconfig directory" && rm -rf /etc/portage/savedconfig || true"""
        subprocess.run(["genpack-helper", "nspawn", "--console=pipe", lower_image, "sh"], input=script, text=True, check=True)

    # apply patches
    if os.path.isdir("patches"):
        logging.info(f"Installing patches...")
        subprocess.run(["genpack-helper", "nspawn", lower_image, 'rsync', '-rlptD', "--delete", "/mnt/host/patches", "/etc/portage"], check=True)
    else:
        script = """[ -d /etc/portage/patches ] && echo "Removing existing patches directory" && rm -rf /etc/portage/patches || true"""
        subprocess.run(["genpack-helper", "nspawn", "--console=pipe", lower_image, "sh"], input=script, text=True, check=True)
        
    # apply kernel config
    if os.path.isdir("kernel"):
        logging.info(f"Installing kernel config...")
        # NOTE: trailing slash on the source copies the *contents* of kernel/
        # into /etc/kernel (so kernel/config.d/ -> /etc/kernel/config.d/, which
        # is where kernel-build.eclass looks). Without it rsync nests the dir as
        # /etc/kernel/kernel/ and the fragments are never read. --delete is
        # omitted so we don't wipe the kernel package's own /etc/kernel entries
        # (install.d, postinst.d, preinst.d).
        #
        # kernel/arch-<arch>/ subdirs are per-architecture overlays applied in a
        # second pass below; exclude them from this arch-agnostic first pass so
        # they don't leak into other arches (the /-anchored pattern matches only
        # the top-level arch-* entries of the transfer root).
        subprocess.run(["genpack-helper", "nspawn", lower_image, 'rsync', '-rlptD', "--exclude=/arch-*", "/mnt/host/kernel/", "/etc/kernel"], check=True)
        # Per-arch overlay: rsync kernel/arch-<arch>/ *on top* of /etc/kernel
        # (contents-merge, no --delete) so e.g. kernel/arch-riscv64/config.d/
        # zz-no-kcfi.config layers onto the shared config.d/. This lets one
        # artifact express arch-specific kernel config (e.g. disable kCFI on
        # riscv64 while keeping it on x86_64) without forking the whole tree.
        # NOTE: kernel-build.eclass merges config.d/*.config in filename order
        # (last wins), and digits sort before letters -- so an override meant to
        # beat clang.config must sort AFTER it (use a 'zz-' prefix, not a number).
        #
        # --ignore-times is REQUIRED here: this overlay may place a file with the
        # SAME name as a base file (full per-arch replacement style, e.g.
        # arch-riscv64/config.d/clang.config overwriting the shared one). rsync's
        # default quick-check skips when size AND mtime match, and a git checkout
        # stamps every file with the same mtime -- so a same-size same-name file
        # would be silently skipped, leaving the base version. --ignore-times
        # forces the overlay to always win regardless of timestamps. (--delete is
        # still omitted: the overlay adds/overwrites, it must not wipe base files.)
        if os.path.isdir(f"kernel/arch-{arch}"):
            logging.info(f"Overlaying per-arch kernel config (arch-{arch})...")
            subprocess.run(["genpack-helper", "nspawn", lower_image, 'rsync', '-rlptD', "--ignore-times", f"/mnt/host/kernel/arch-{arch}/", "/etc/kernel"], check=True)
    else:
        script = """[ -d /etc/kernel ] && echo "Removing existing kernel directory" && rm -rf /etc/kernel || true"""
        subprocess.run(["genpack-helper", "nspawn", "--console=pipe", lower_image, "sh"], input=script, text=True, check=True)

    # apply env
    if os.path.isdir("env"):
        logging.info(f"Installing env...")
        subprocess.run(["genpack-helper", "nspawn", lower_image, 'rsync', '-rlptD', "--delete", "/mnt/host/env", "/etc/portage"], check=True)
    else:
        script = """[ -d /etc/portage/env ] && echo "Removing existing env directory" && rm -rf /etc/portage/env || true"""
        subprocess.run(["genpack-helper", "nspawn", "--console=pipe", lower_image, "sh"], input=script, text=True, check=True)

    # apply local overlay
    if os.path.isdir("overlay"):
        logging.info(f"Installing local overlay...")
        subprocess.run(["genpack-helper", "nspawn", lower_image, 'rsync', '-rlptD', "--delete", "/mnt/host/overlay/", "/var/db/repos/genpack-local-overlay"], check=True)
        script = """[ ! -f /etc/portage/repos.conf/genpack-local-overlay.conf ] && echo "Creating repos.conf for genpack-local-overlay" && mkdir -p /etc/portage/repos.conf && echo -e '[genpack-local-overlay]\nlocation=/var/db/repos/genpack-local-overlay' > /etc/portage/repos.conf/genpack-local-overlay.conf || true"""
        subprocess.run(["genpack-helper", "nspawn", "--console=pipe", lower_image, "sh"], input=script, text=True, check=True)
        script = """[ ! -f /var/db/repos/genpack-local-overlay/metadata/layout.conf ] && echo "Creating layout.conf for genpack-local-overlay" && mkdir -p /var/db/repos/genpack-local-overlay/metadata && echo -e 'masters = gentoo' > /var/db/repos/genpack-local-overlay/metadata/layout.conf || true"""
        subprocess.run(["genpack-helper", "nspawn", "--console=pipe", lower_image, "sh"], input=script, text=True, check=True)
        script = """[ ! -f /var/db/repos/genpack-local-overlay/profiles/repo_name ] && echo "Creating repo_name for local overlay" && mkdir -p /var/db/repos/genpack-local-overlay/profiles && echo 'genpack-local-overlay' > /var/db/repos/genpack-local-overlay/profiles/repo_name || true"""
        subprocess.run(["genpack-helper", "nspawn", "--console=pipe", lower_image, "sh"], input=script, text=True, check=True)
    else:
        script = """[ -f /etc/portage/repos.conf/genpack-local-overlay.conf ] && echo "Removing existing repos.conf for genpack-local-overlay" && rm -f /etc/portage/repos.conf/genpack-local-overlay.conf || true"""
        subprocess.run(["genpack-helper", "nspawn", "--console=pipe", lower_image, "sh"], input=script, text=True, check=True)

    # After the local overlay is set up (but before the expensive emerge), give artifacts
    # a chance to regenerate Manifests for their local ebuilds. This runs inside the Lower
    # container where /var/cache/distfiles is writable, allowing normal users to maintain
    # proper DIST checksums without host-level distfiles write permission.
    if os.path.isdir("overlay"):
        _maybe_regenerate_local_overlay_manifests(lower_image)

def set_profile(lower_image, profile_name):
    arch_map = {
        "x86_64": "amd64",
        "aarch64": "arm64",
        "i686": "x86",
        "riscv64": "riscv",
    }
    portage_arch = arch_map.get(arch, None)
    exact_profile_name = "genpack-overlay:genpack/" + portage_arch
    if profile_name is not None and profile_name != "":
        exact_profile_name += "/" + profile_name
    print(f"Setting gentoo profile to {exact_profile_name}...")
    nspawn_opts = []
    if overlay_override is not None:
        nspawn_opts.append(f"--genpack-overlay-dir={overlay_override}")
    subprocess.run(["genpack-helper", "nspawn"] + nspawn_opts + [lower_image, "eselect", "profile", "set", exact_profile_name], check=True)

def load_genpack_json(directory="."):
    json_parser, json_file = None, None

    genpack_json5 = os.path.join(directory, "genpack.json5")
    if os.path.isfile(genpack_json5):
        json_parser = json5
        json_file = genpack_json5
    genpack_json = os.path.join(directory, "genpack.json")
    if os.path.isfile(genpack_json):
        if json_parser is None:
            json_parser = json
            json_file = genpack_json
        else:
            raise ValueError("Both genpack.json5 and genpack.json found. Please remove one of them.")
    if json_file is None:
        raise FileNotFoundError("""Neither genpack.json5 nor genpack.json file found. `echo '{"packages":["genpack/paravirt"]}' > genpack.json5` or so to create the minimal one.""")

    #else
    return (json_parser.load(open(json_file, "r")), os.path.getmtime(json_file))

def merge_genpack_json(trunk, branch, path, allowed_properties = ["profile", "outfile","devel","packages","buildtime_packages",
                                                           "buildtime_packages_first",
                                                           "accept_keywords","use","mask","license","env","binpkg_excludes","users","groups",
                                                           "setup_commands", "services", "arch","variants", ], variant = None):
    if not isinstance(trunk, dict):
        raise ValueError("trunk must be a dictionary")
    #else
    path_str = " > ".join(path)
    if not isinstance(branch, dict):
        raise ValueError(f"branch at {path_str} must be a dictionary")

    if "profile" in allowed_properties and "profile" in branch:
        if not isinstance(branch["profile"], str):
            raise ValueError(f"profile at {path_str} must be a string")
        #else
        trunk["profile"] = branch["profile"]

    if "outfile" in allowed_properties and "outfile" in branch:
        trunk["outfile"] = branch["outfile"]
    
    if "devel" in allowed_properties and "devel" in branch:
        if not isinstance(branch["devel"], bool):
            raise ValueError(f"devel at {path_str} must be a boolean")
        #else
        trunk["devel"] = branch["devel"]

    # Opt-in: emerge @genpack-buildtime in a separate pass *before* the main
    # (@world @genpack-runtime @genpack-buildtime) emerge. See ADR-0003.
    if "buildtime_packages_first" in allowed_properties and "buildtime_packages_first" in branch:
        if not isinstance(branch["buildtime_packages_first"], bool):
            raise ValueError(f"buildtime_packages_first at {path_str} must be a boolean")
        #else
        trunk["buildtime_packages_first"] = branch["buildtime_packages_first"]

    if "packages" in allowed_properties and "packages" in branch:
        if not isinstance(branch["packages"], list):
            raise ValueError(f"packages at {path_str} must be a list")
        #else
        if "packages" not in trunk: trunk["packages"] = []
        for package in branch["packages"]:
            if package[0] == '-':
                package = package[1:]
                if package in trunk["packages"]:
                    trunk["packages"].remove(package)
            elif package not in trunk["packages"]:
                trunk["packages"].append(package)

    if "buildtime_packages" in allowed_properties:
        if "buildtime-packages" in branch:
            raise ValueError(f"buildtime-packages at {path_str} is deprecated, use buildtime_packages instead")
        if "buildtime_packages" in branch:
            if not isinstance(branch["buildtime_packages"], list):
                raise ValueError(f"buildtime_packages at {path_str} must be a list")
            #else
            if "buildtime_packages" not in trunk: trunk["buildtime_packages"] = []
            for package in branch["buildtime_packages"]:
                if package not in trunk["buildtime_packages"]:
                    trunk["buildtime_packages"].append(package)
    
    if "accept_keywords" in allowed_properties and "accept_keywords" in branch:
        if not isinstance(branch["accept_keywords"], dict):
            raise ValueError(f"accept_keywords at {path_str} must be a dictionary")
        #else
        if "accept_keywords" not in trunk: trunk["accept_keywords"] = {}
        for k, v in branch["accept_keywords"].items():
            trunk["accept_keywords"][k] = v

    if "use" in allowed_properties and "use" in branch:
        if not isinstance(branch["use"], dict):
            raise ValueError(f"use at {path_str} must be a dictionary")
        #else
        if "use" not in trunk: trunk["use"] = {}
        for k, v in branch["use"].items():
            trunk["use"][k] = v # TODO: merge if already exists
    
    if "mask" in allowed_properties and "mask" in branch:
        if not isinstance(branch["mask"], list):
            raise ValueError(f"mask at {path_str} must be a list")
        #else
        if "mask" not in trunk: trunk["mask"] = []
        for package in branch["mask"]:
            if package not in trunk["mask"]:
                trunk["mask"].append(package)

    if "license" in allowed_properties and "license" in branch:
        if not isinstance(branch["license"], dict):
            raise ValueError(f"license at {path_str} must be a dictionary")
        #else
        if "license" not in trunk: trunk["license"] = {}
        for k, v in branch["license"].items():
            trunk["license"][k] = v
    
    if "env" in allowed_properties and "env" in branch:
        if not isinstance(branch["env"], dict):
            raise ValueError(f"env at {path_str} must be a dictionary")
        #else
        if "env" not in trunk: trunk["env"] = {}
        for k, v in branch["env"].items():
            trunk["env"][k] = v
    
    if "binpkg_excludes" in allowed_properties:
        if "binpkg-exclude" in branch:
            raise ValueError(f"binpkg-exclude at {path_str} is deprecated, use binpkg_excludes instead")
        if "binpkg_excludes" in branch:
            if not isinstance(branch["binpkg_excludes"], (str, list)):
                raise ValueError(f"binpkg_excludes at {path_str} must be a string or a list of strings")
            #else
            if "binpkg_excludes" not in trunk: trunk["binpkg_excludes"] = []
            if isinstance(branch["binpkg_excludes"], str):
                branch["binpkg_excludes"] = [branch["binpkg_excludes"]]
            for package in branch["binpkg_excludes"]:
                if package not in trunk["binpkg_excludes"]:
                    trunk["binpkg_excludes"].append(package)

    if "users" in allowed_properties and "users" in branch:
        if not isinstance(branch["users"], list):
            raise ValueError(f"users at {path_str} must be a list")
        #else
        if "users" not in trunk: trunk["users"] = []
        trunk["users"] += branch["users"]

    if "groups" in allowed_properties and "groups" in branch:
        if not isinstance(branch["groups"], list):
            raise ValueError(f"groups at {path_str} must be a list")
        #else
        if "groups" not in trunk: trunk["groups"] = []
        trunk["groups"] += branch["groups"]
    
    if "setup_commands" in allowed_properties and "setup_commands" in branch:
        if not isinstance(branch["setup_commands"], list):
            raise ValueError(f"setup_commands at {path_str} must be a list")
        #else
        if "setup_commands" not in trunk: trunk["setup_commands"] = []
        for cmd in branch["setup_commands"]:
            trunk["setup_commands"].append(cmd)

    if "services" in allowed_properties and "services" in branch:
        if not isinstance(branch["services"], list):
            raise ValueError(f"services at {path_str} must be a list")
        #else
        if "services" not in trunk: trunk["services"] = []
        for service in branch["services"]:
            if service not in trunk["services"]:
                trunk["services"].append(service)
    
    if "arch" in allowed_properties and "arch" in branch:
        if not isinstance(branch["arch"], dict):
            raise ValueError(f"arch at {path_str} must be a dictionary")
        #else
        for k, v in branch["arch"].items():
            if not isinstance(k, str):
                raise ValueError(f"arch at {path_str} must be a string")
            if arch in k.split('|'):
                merge_genpack_json(trunk, v, path + [f"arch={k}"], [
                    "packages","buildtime_packages",
                    "accept_keywords","use","mask","license","env","binpkg_excludes","setup_commands","services"
                ])
    
    if "variants" in allowed_properties and "variants" in branch and variant is not None:
        if not isinstance(branch["variants"], dict):    
            raise ValueError(f"variants at {path_str} must be a dictionary")
        #else
        if isinstance(variant, Variant): variant = variant.name
        if variant in branch["variants"]:
            merge_genpack_json(trunk, branch["variants"][variant], path + [f"variant={variant}"], [
                "name","profile","outfile","packages","buildtime_packages",
                "buildtime_packages_first",
                "accept_keywords","use","mask","license","env","binpkg_excludes","users","groups",
                "services","setup_commands","arch"
            ])

def create_work_root():
    try:
        os.makedirs(work_root, exist_ok=False)
        # add +d attribute to work_root to exclude from backup,
        # preserving any attributes already set by filesystem inheritance
        FS_IOC_GETFLAGS = 0x80086601
        FS_IOC_SETFLAGS = 0x40086602
        FS_NODUMP_FL    = 0x00000040
        fd = os.open(work_root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            flags = struct.unpack("i", fcntl.ioctl(fd, FS_IOC_GETFLAGS, struct.pack("i", 0)))[0]
            fcntl.ioctl(fd, FS_IOC_SETFLAGS, struct.pack("i", flags | FS_NODUMP_FL))
        finally:
            os.close(fd)
    except FileExistsError:
        if not os.path.isdir(work_root):
            raise

def lower(variant=None, devel=False):
    logging.info("Processing lower layer...")
    create_work_root()
    os.makedirs(work_dir, exist_ok=True)
    # todo: create .gitignore in work_root
    stage3_is_new = False
    stage3_url = get_latest_stage3_tarball_url()
    logging.info(f"Latest stage3 tarball URL: {stage3_url}")
    stage3_headers = get_headers(stage3_url)
    stage3_tarball = os.path.join(work_dir, "stage3.tar.xz")
    stage3_saved_headers_path = os.path.join(work_dir, "stage3.tar.xz.headers")
    stage3_saved_headers = open(stage3_saved_headers_path).read().strip() if os.path.isfile(stage3_saved_headers_path) else None
    if stage3_saved_headers != headers_to_info(stage3_headers):
        logging.info("Stage3 tarball info has changed, downloading new tarball.")
        stage3_headers = download(stage3_url, stage3_tarball)
        stage3_is_new = True
    
    portage_is_new = False
    portage_url = get_latest_portage_tarball_url()
    logging.info(f"Latest portage tarball URL: {portage_url}")
    portage_headers = get_headers(portage_url)
    portage_tarball = os.path.join(work_root, "portage.tar.xz") # because portage tarball is not architecture specific
    portage_saved_headers_path = os.path.join(work_root, "portage.tar.xz.headers")
    portage_saved_headers = open(portage_saved_headers_path).read().strip() if os.path.isfile(portage_saved_headers_path) else None
    if portage_saved_headers != headers_to_info(portage_headers):
        logging.info("Portage tarball info has changed, downloading new tarball.")
        portage_headers = download(portage_url, portage_tarball)
        portage_is_new = True
    
    overlay_is_new = False
    overlay_url = get_latest_overlay_tarball_url()
    logging.info(f"Latest genpack overlay tarball URL: {overlay_url}")
    overlay_headers = get_headers(overlay_url)
    overlay_tarball = os.path.join(work_root, "genpack-overlay.tar.gz")
    overlay_saved_headers_path = os.path.join(work_root, "genpack-overlay.tar.gz.headers")
    overlay_saved_headers = open(overlay_saved_headers_path).read().strip() if os.path.isfile(overlay_saved_headers_path) else None
    if overlay_saved_headers != headers_to_info(overlay_headers):
        logging.debug(f"Overlay headers mismatch: saved={repr(overlay_saved_headers)} current={repr(headers_to_info(overlay_headers))}")
        logging.info("Genpack overlay tarball info has changed, downloading new tarball.")
        overlay_headers = download(overlay_url, overlay_tarball)
        overlay_is_new = True

    if stage3_is_new or not os.path.isfile(variant.lower_image):
        setup_lower_image(variant.lower_image, stage3_tarball, portage_tarball, overlay_tarball)
        with open(stage3_saved_headers_path, 'w') as f:
            f.write(headers_to_info(stage3_headers))
        # the vardb is now the bare stage3 baseline; remember that a full build
        # has not happened yet so the circular-dep breaker runs (and keeps
        # running across failed retries until lower.done is written)
        open(variant.lower_fresh, "w").close()
    else:
        if portage_is_new:
            replace_portage(variant.lower_image, portage_tarball)
        if overlay_is_new:
            replace_overlay(variant.lower_image, overlay_tarball)

    if portage_is_new:
        with open(portage_saved_headers_path, 'w') as f:
            f.write(headers_to_info(portage_headers))

    if overlay_is_new:
        with open(overlay_saved_headers_path, 'w') as f:
            f.write(headers_to_info(overlay_headers))
    
    if os.path.exists(variant.lower_done) and (stage3_is_new or portage_is_new or overlay_is_new):
        logging.info(f"Removing old {variant.lower_done} file due to changes in stage3, portage, or overlay.")
        os.remove(variant.lower_done)

    if os.path.exists(variant.lower_done):
        logging.info("Lower image is up-to-date, skipping.")
        return

    # merge main genpack.json
    merged_genpack_json = {}
    merge_genpack_json(merged_genpack_json, genpack_json, ["genpack.json"],
        ["profile","packages","buildtime_packages","buildtime_packages_first",
            "accept_keywords","use","mask","license","env","binpkg_excludes",
            "arch","variants"], variant)

    # profile はバリアントで上書きされ得るため、必ずマージ後の値を参照する
    profile = merged_genpack_json.get("profile", None)
    set_profile(variant.lower_image, profile)

    #devel = devel or merged_genpack_json.get("devel", False)

    apply_portage_sets_and_flags(variant.lower_image, 
                                merged_genpack_json.get("packages", []),
                                merged_genpack_json.get("buildtime_packages", []),
                                merged_genpack_json.get("accept_keywords", {}),
                                merged_genpack_json.get("use", {}), 
                                merged_genpack_json.get("license", {}), 
                                merged_genpack_json.get("mask", []),
                                merged_genpack_json.get("env", {}))

    # binpkg_excludes
    binpkg_excludes = merged_genpack_json.get("binpkg_excludes", [])
    if isinstance(binpkg_excludes, str):
        binpkg_excludes = [binpkg_excludes]
    elif not isinstance(binpkg_excludes, list):
        raise ValueError("binpkg-excludes must be a string or a list of strings")

    nspawn_opts = []
    if not independent_binpkgs:
        os.makedirs(binpkgs_dir, exist_ok=True)
        nspawn_opts.append(f"--binpkgs-dir={binpkgs_dir}")
    if overlay_override is not None:
        nspawn_opts.append(f"--genpack-overlay-dir={overlay_override}")
    if is_emulated_build():
        # qemu-user cannot create its internal threads inside the PID namespace
        # portage's pid-sandbox sets up for each ebuild phase (Gentoo bug #703278)
        nspawn_opts.append("--setenv=FEATURES=-pid-sandbox")

    # --makeopts: set MAKEOPTS in the build container to cap per-package build
    # parallelism (e.g. "-j4"). Without this, MAKEOPTS is empty and ninja/meson
    # fall back to nproc(+2) jobs per package, which can OOM memory-constrained
    # builders. Independent of --parallel (which only caps emerge's package-level
    # --jobs/--load-average).
    if makeopts is not None:
        nspawn_opts.append(f"--setenv=MAKEOPTS={makeopts}")

    emerge_parallel_opts = []
    if parallel:
        nproc = os.cpu_count() or 1
        emerge_parallel_opts = [f"--jobs={nproc}", f"--load-average={nproc}"]

    # circular dependency breaker
    if "circulardep-breaker" in genpack_json:
        raise ValueError("Use circulardep_breaker instead of circulardep-breaker in genpack.json")
    if "circulardep_breaker" in genpack_json:
        circulardep_breaker_packages = genpack_json["circulardep_breaker"].get("packages", [])
        circulardep_breaker_use = genpack_json["circulardep_breaker"].get("use", None)
        if len(circulardep_breaker_packages) > 0:
            logging.info("Emerging circular dependency breaker packages...")
            circulardep_breaker_nspawn_opts = nspawn_opts.copy()
            if circulardep_breaker_use:
                logging.info(f"Setting circulardep_breaker USE flags to: {circulardep_breaker_use}")
                circulardep_breaker_nspawn_opts.append(f"--setenv=USE={circulardep_breaker_use}")
            else:
                logging.warning("circulardep_breaker use is not set, proceeding without setting USE flags.")
            emerge_cmd = ["emerge", "-bk", "--binpkg-respect-use=y", "-u", "--keep-going"] + emerge_parallel_opts
            if len(binpkg_excludes) > 0:
                emerge_cmd += ["--usepkg-exclude", " ".join(binpkg_excludes)]
                emerge_cmd += ["--buildpkg-exclude", " ".join(binpkg_excludes)]
            emerge_cmd += circulardep_breaker_packages
            logging.debug(f"Circulardep breaker emerge command: {' '.join(emerge_cmd)}")
            subprocess.run(["genpack-helper", "nspawn"] + circulardep_breaker_nspawn_opts + [variant.lower_image] + emerge_cmd, check=True)

    # automatic circular dependency breaker. only needed when packages get
    # compiled from source (warm binpkgs let emerge install in any order,
    # ignoring build-time dependency cycles), i.e. on a freshly extracted lower
    # image. lower.fresh marks that state and persists across failed retries.
    # --break-circular-deps forces it for the rare case where a USE change on an
    # already-built image introduces a new cycle.
    if os.path.exists(variant.lower_fresh) or break_circular_deps:
        # genpack-progs is installed with --nodeps because its full dependency
        # closure is resolved by the main emerge right after (it is part of
        # @system via the profile)
        logging.info("Checking for circular dependencies...")
        subprocess.run(["genpack-helper", "nspawn"] + nspawn_opts + [variant.lower_image,
                        "emerge", "--oneshot", "--update", "--nodeps", "-bk", "--binpkg-respect-use=y",
                        "genpack/genpack-progs"], check=True)
        breaker_available = subprocess.run(["genpack-helper", "nspawn", "--console=pipe"] + nspawn_opts
                        + [variant.lower_image, "which", "genpack-break-circular-dep"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
        if breaker_available:
            subprocess.run(["genpack-helper", "nspawn"] + nspawn_opts + [variant.lower_image,
                            "genpack-break-circular-dep"] + emerge_parallel_opts, check=True)
        else:
            logging.warning("genpack-break-circular-dep not available (genpack-progs too old?), skipping automatic circular dependency check.")

    # Opt-in: emerge @genpack-buildtime in its own pass *before* the main emerge.
    # buildtime_packages normally just means "in the Lower, kept out of the final
    # image"; portage merges them together with runtime packages and resolves order
    # via declared dependencies. But a build-env tool that a runtime package needs
    # *without* a declared dependency (e.g. a clang/LLVM toolchain imposed on
    # gentoo-kernel via package.env) has no dependency edge, so portage cannot
    # guarantee it is built first — and under --parallel they race. This flag lets
    # such artifacts opt in to seeding buildtime_packages into the build environment
    # first (a separate emerge process, so PATH/profile.env are also refreshed for
    # the main pass). See ADR-0003.
    if merged_genpack_json.get("buildtime_packages_first", False) \
            and len(merged_genpack_json.get("buildtime_packages", [])) > 0:
        logging.info("Emerging buildtime_packages first (buildtime_packages_first=true)...")
        emerge_cmd = ["emerge", "-bk", "--binpkg-respect-use=y", "-uDN", "--keep-going"] + emerge_parallel_opts
        if len(binpkg_excludes) > 0:
            emerge_cmd += ["--usepkg-exclude", " ".join(binpkg_excludes)]
            emerge_cmd += ["--buildpkg-exclude", " ".join(binpkg_excludes)]
        emerge_cmd += ["@genpack-buildtime"]
        subprocess.run(["genpack-helper", "nspawn"] + nspawn_opts + [variant.lower_image] + emerge_cmd, check=True)

    logging.info("Emerging all packages...")
    emerge_cmd = ["emerge", "-bk", "--binpkg-respect-use=y", "-uDN", "--keep-going"] + emerge_parallel_opts
    if len(binpkg_excludes) > 0:
        emerge_cmd += ["--usepkg-exclude", " ".join(binpkg_excludes)]
        emerge_cmd += ["--buildpkg-exclude", " ".join(binpkg_excludes)]
    emerge_cmd += ["@world", "@genpack-runtime", "@genpack-buildtime"]
    subprocess.run(["genpack-helper", "nspawn"] + nspawn_opts + [variant.lower_image] + emerge_cmd, check=True)
    logging.info("Rebuilding kernel modules if necessary...")
    subprocess.run(["genpack-helper", "nspawn"] + nspawn_opts + [variant.lower_image, "rebuild-kernel-modules-if-necessary"], check=True)

    logging.info("Rebuilding preserved packages...")
    emerge_cmd = ["emerge", "-bk", "--binpkg-respect-use=y"] + emerge_parallel_opts
    if len(binpkg_excludes) > 0:
        emerge_cmd += ["--usepkg-exclude", " ".join(binpkg_excludes)]
        emerge_cmd += ["--buildpkg-exclude", " ".join(binpkg_excludes)]
    emerge_cmd += ["@preserved-rebuild"]
    subprocess.run(["genpack-helper", "nspawn"] + nspawn_opts + [variant.lower_image] + emerge_cmd, check=True)

    logging.info("Unmerging masked packages...")
    subprocess.run(["genpack-helper", "nspawn"] + nspawn_opts + [variant.lower_image, "genpack-unmerge-masked-packages"] + emerge_parallel_opts, check=True)

    logging.info("Cleaning up...")
    # Run depclean on its own so we can fall back to --with-bdeps=n on failure.
    # The default depclean (--with-bdeps=y) keeps build-time dependencies and, as
    # a safety measure, aborts entirely when they can't all be resolved (e.g. mid
    # python-target migration). In the lower layer only the runtime/buildtime
    # package sets and their runtime closure need to survive, so dropping build
    # deps is a safe fallback that also slims the layer.
    depclean_cmd = ["genpack-helper", "nspawn"] + nspawn_opts + [variant.lower_image, "emerge", "--depclean"]
    if deep_depclean:
        subprocess.run(depclean_cmd + ["--with-bdeps=n"], check=True)
    elif subprocess.run(depclean_cmd).returncode != 0:
        logging.warning("emerge --depclean failed; retrying with --with-bdeps=n")
        subprocess.run(depclean_cmd + ["--with-bdeps=n"], check=True)

    cleanup_cmd = "etc-update --automode -5"
    cleanup_cmd += " && eclean-dist -d"
    cleanup_cmd += " && eclean-pkg"
    if independent_binpkgs:
        cleanup_cmd += " -d" # with independent binpkgs, we can clean up binpkgs more aggressively
    subprocess.run(["genpack-helper", "nspawn"] + nspawn_opts + [variant.lower_image, "sh", "-c", cleanup_cmd], check=True)

    with open(variant.lower_done, "w") as f:
        f.write("lower build complete\n")
    # a full build succeeded; the image is no longer in the fresh state, so the
    # circular-dep breaker can be skipped on subsequent incremental rebuilds
    if os.path.exists(variant.lower_fresh):
        os.remove(variant.lower_fresh)


def _maybe_regenerate_local_overlay_manifests(lower_image):
    """Regenerate Manifests for local overlay ebuilds inside the Lower container.

    Simple policy:
    - If a package directory under the host's `overlay/` contains .ebuild files
      but has no `Manifest` file on the host side, we trigger manifest generation
      inside the Lower container (where /var/cache/distfiles is writable).

    Because we no longer protect Manifests with an rsync filter, any previously
    generated Manifest inside the Lower image will be deleted on the next Lower
    run. Therefore, we simply (re)generate whenever the host has no Manifest.

    This keeps the developer experience simple: you can completely ignore
    Manifest files for your local overlay packages.
    """
    if not os.path.isdir("overlay"):
        return

    packages_to_update = []

    for category in os.listdir("overlay"):
        cat_path = os.path.join("overlay", category)
        if not os.path.isdir(cat_path):
            continue
        for package in os.listdir(cat_path):
            pkg_path = os.path.join(cat_path, package)
            if not os.path.isdir(pkg_path):
                continue

            # Does this package have any ebuilds?
            has_ebuild = any(
                f.endswith(".ebuild")
                for f in os.listdir(pkg_path)
                if os.path.isfile(os.path.join(pkg_path, f))
            )
            if not has_ebuild:
                continue

            # If the host has no Manifest, we need to generate one inside Lower.
            manifest = os.path.join(pkg_path, "Manifest")
            if not os.path.isfile(manifest):
                packages_to_update.append(f"{category}/{package}")

    if not packages_to_update:
        return

    logging.info(f"Regenerating Manifests for local overlay: {packages_to_update}")

    # Build a small fixed shell script to run inside the container.
    script_lines = ["#!/bin/sh", "set -e"]
    for p in packages_to_update:
        # Find one ebuild in the package (any version is fine for manifest regeneration)
        script_lines.append(
            f'ebuild_file=$(find "/var/db/repos/genpack-local-overlay/{p}" -maxdepth 1 -name "*.ebuild" | head -1)'
        )
        script_lines.append(
            'if [ -n "$ebuild_file" ]; then'
        )
        script_lines.append(
            '    ebuild "$ebuild_file" manifest || true'
        )
        script_lines.append('fi')

    script = "\n".join(script_lines) + "\n"

    # Execute the script inside the Lower container (as root, with proper Portage env)
    subprocess.run(
        ["genpack-helper", "nspawn", "--console=pipe", lower_image, "sh"],
        input=script,
        text=True,
        check=False,   # don't fail the whole lower build if one manifest fails
    )


def bash(variant, command=None):
    nspawn_opts = []
    if not independent_binpkgs:
        os.makedirs(binpkgs_dir, exist_ok=True)
        nspawn_opts.append("--binpkgs-dir=" + binpkgs_dir)
    if overlay_override is not None:
        nspawn_opts.append(f"--genpack-overlay-dir={overlay_override}")
    if command:
        logging.info("Running command in the lower image.")
        subprocess.run(["genpack-helper", "nspawn"] + nspawn_opts + [variant.lower_image] + command, check=True)
    else:
        logging.info("Running bash in the lower image for debugging.")
        subprocess.run(["genpack-helper", "nspawn"] + nspawn_opts + [variant.lower_image, "bash"])

def get_artifact_commit_id():
    """Return the git revision of the artifact directory.

    When the working tree has uncommitted changes (untracked files included),
    " (with local changes)" is appended, so that the first whitespace-separated
    field is always the SHA, just like /.genpack/timestamp.commit.

    git must be run here on the host, not inside the build container: the
    container has no git, only the current directory is bound into it (so .git
    may be out of reach), and the repository would be owned by another user.
    """
    def git(*args):
        result = subprocess.run(["git"] + list(args), capture_output=True, text=True)
        if result.returncode != 0:
            raise Exception(f"'git {' '.join(args)}' failed: {result.stderr.strip()}")
        #else
        return result.stdout
    commit_id = git("rev-parse", "HEAD").strip()
    # git status alone would miss ignored files, but genpack feeds the build
    # input directories to the build regardless of what git thinks of them
    # (files/ is copied into the image wholesale). Look for ignored files there
    # too, restricted to those paths so that work/ and the built images -- which
    # genpack itself generates and gitignores -- don't mark every build dirty.
    dirty = git("status", "--porcelain").strip() != "" \
        or git("ls-files", "--others", "--ignored", "--exclude-standard", "--",
               *GENPACK_JSON_FILES, *BUILD_INPUT_DIRS).strip() != ""
    return commit_id + (" (with local changes)" if dirty else "")

def upper(variant):
    logging.info("Processing upper layer...")
    if not os.path.isfile(variant.lower_image) or not os.path.exists(variant.lower_done):
        raise FileNotFoundError(f"Lower image {variant.lower_image} or lower completion marker {variant.lower_done} does not exist. Please run 'genpack lower' first.")

    # A lower image built before metadata generation was split out has neither
    # command. Check before anything expensive, since 'genpack upper' does not
    # rebuild the lower layer the way 'genpack build' does.
    required_commands = ["genpack-package-scripts", "genpack-generate-metadata"]
    if subprocess.run(["genpack-helper", "nspawn", "--console=pipe", variant.lower_image,
                       "sh", "-c", " && ".join(f"command -v {c}" for c in required_commands)],
                      capture_output=True, text=True).returncode != 0:
        raise Exception(f"Lower image {variant.lower_image} does not provide {' and '.join(required_commands)}. "
                        "It carries a genpack-progs from before metadata generation was split out; run 'genpack lower' to rebuild it.")

    # always recreate upper image fresh
    if os.path.isfile(variant.upper_image):
        logging.info(f"Removing existing upper image {variant.upper_image} for fresh rebuild.")
        os.remove(variant.upper_image)
    with open(variant.upper_image, "wb") as f:
        f.seek(DEFAULT_UPPER_SIZE_IN_GIB * 1024 * 1024 * 1024 - 1)
        f.write(b'\x00')
    try:
        logging.info(f"Formatting filesystem on {variant.upper_image}")
        subprocess.run(['mkfs.ext4', '-O', '^has_journal', variant.upper_image], check=True)
        logging.info("Filesystem formatted successfully.")
    except:
        logging.error(f"Failed to format filesystem on {variant.upper_image}.")
        os.remove(variant.upper_image)
        raise

    os.makedirs(download_dir, exist_ok=True)
    nspawn_opts = []
    if overlay_override is not None:
        nspawn_opts.append(f"--genpack-overlay-dir={overlay_override}")
    if is_emulated_build():
        # package scripts may run emerge (e.g. --config for initramfs generation),
        # which hits the same pid-sandbox limitation as the lower phase (Gentoo bug #703278)
        nspawn_opts.append("--setenv=FEATURES=-pid-sandbox")

    # merge genpack.json for profile/groups/users/services
    # (profile はバリアントで上書きされ得るため、マージ後の値を使う)
    merged_genpack_json = {}
    merge_genpack_json(merged_genpack_json, genpack_json, ["genpack.json"], [
        "profile", "users","groups", "services", "arch", "variants"
    ], variant)

    # build env opts shared across nspawn calls
    env_opts = ["-E", f"ARTIFACT={genpack_json['name']}"]
    profile = merged_genpack_json.get("profile", None)
    if profile:
        env_opts += ["-E", f"PROFILE={profile}"]
    if variant.name is not None:
        env_opts += ["-E", f"VARIANT={variant.name}"]
    if genpack_json.get("include_commit_id", False):
        # opt-in なので、取れないなら黙って続けずビルドを止める
        try:
            commit_id = get_artifact_commit_id()
        except Exception as e:
            raise Exception(f"include_commit_id is specified, but the commit ID could not be determined: {e}")
        #else
        logging.info(f"Artifact commit ID: {commit_id}")
        env_opts += ["-E", f"COMMIT_ID={commit_id}"]

    # 1. execute package scripts (must run before artifact scripts)
    logging.info("Executing package scripts...")
    subprocess.run(["genpack-helper", "nspawn"] + nspawn_opts + [
                    f"--download-dir={download_dir}",
                    f"--overlay-image={variant.upper_image}:upper",
                    *env_opts,
                    variant.lower_image, "genpack-package-scripts"],
                    check=True)

    # 2. create groups
    groups = merged_genpack_json.get("groups", [])
    for group in groups:
        name = group if isinstance(group, str) else None
        gid = None
        if name is None:
            if not isinstance(group, dict): raise Exception("group must be string or dict")
            #else
            if "name" not in group: raise Exception("group dict must have 'name' key")
            #else
            name = group["name"]
            if "gid" in group: gid = group["gid"]
        groupadd_cmd = ["groupadd"]
        if gid is not None: groupadd_cmd += ["-g", str(gid)]
        groupadd_cmd.append(name)
        logging.info("Creating group %s..." % name)
        subprocess.run(["genpack-helper", "nspawn"] + nspawn_opts + [f"--overlay-image={variant.upper_image}:upper", variant.lower_image] + groupadd_cmd, check=True)

    # 3. create users
    users = merged_genpack_json.get("users", [])
    for user in users:
        name = user if isinstance(user, str) else None
        if name is None:
            if not isinstance(user, dict): raise Exception("user must be string or dict")
            #else
            if "name" not in user: raise Exception("user dict must have 'name' key")
            #else
            name = user["name"]
        uid = user.get("uid", None)
        comment = user.get("comment", None)
        home = user.get("home", None)
        create_home = user.get("create_home", user.get("create-home", True))
        shell = user.get("shell", None)
        initial_group = user.get("initial_group", user.get("initial-group", None))
        additional_groups = user.get("additional_groups", user.get("additional-groups", []))
        if isinstance(additional_groups, str):
            additional_groups = [additional_groups]
        elif not isinstance(additional_groups, list):
            raise Exception("additional-groups must be list or string")
        if "shell" in user: shell = user["shell"]
        empty_password = user.get("empty_password", user.get("empty-password", False))
        useradd_cmd = ["useradd"]
        if uid is not None: useradd_cmd += ["-u", str(uid)]
        if comment is not None: useradd_cmd += ["-c", comment]
        if home is not None: useradd_cmd += ["-d", home]
        if initial_group is not None: useradd_cmd += ["-g", initial_group]
        if len(additional_groups) > 0:
            useradd_cmd += ["-G", ",".join(additional_groups)]
        if shell is not None: useradd_cmd += ["-s", shell]
        # -M を明示しない場合は shadow の既定 (login.defs CREATE_HOME=yes) が勝つため、
        # skel 付きホームが作られてしまう。false を明示したら -M で抑える。
        if create_home: useradd_cmd += ["-m"]
        else: useradd_cmd += ["-M"]
        if empty_password: useradd_cmd += ["-p", ""]
        useradd_cmd.append(name)
        logging.info("Creating user %s..." % name)
        subprocess.run(["genpack-helper", "nspawn"] + nspawn_opts + [f"--overlay-image={variant.upper_image}:upper", variant.lower_image] + useradd_cmd, check=True)

    # 4. copy contents from files directory to upper image + execute artifact build scripts
    script = """set -e
if [ -d /mnt/host/files ]; then
    echo "Copying files from /mnt/host/files to upper image..."
    cp -rdv /mnt/host/files/. /
fi
execute-artifact-build-scripts
touch /usr""" # see https://www.freedesktop.org/software/systemd/man/systemd-update-done.service.html
    subprocess.run(["genpack-helper", "nspawn"] + nspawn_opts + [
                    *env_opts,
                    "--console=pipe",
                    f"--download-dir={download_dir}",
                    f"--overlay-image={variant.upper_image}:upper", variant.lower_image,
                    "sh"],
                   input=script, text=True, check=True)

    # 5. setup_commands
    if "setup_commands" in genpack_json:
        setup_commands = genpack_json["setup_commands"]
        if not isinstance(setup_commands, list):
            raise ValueError("setup_commands must be a list")
        for cmd in setup_commands:
            if isinstance(cmd, str):
                logging.info(f"Executing setup command: {cmd}")
                subprocess.run(["genpack-helper", "nspawn"] + nspawn_opts + [
                                f"--overlay-image={variant.upper_image}:upper",
                                f"--download-dir={download_dir}",
                                *env_opts,
                                variant.lower_image, "sh", "-c", cmd], check=True)
            elif isinstance(cmd, dict):
                pass # TBD: support more complex command with options
            else:
                raise ValueError("setup_commands must be a list of strings or dicts")

    # 6. enable services
    services = merged_genpack_json.get("services", [])
    if len(services) > 0:
        subprocess.run(["genpack-helper", "nspawn"] + nspawn_opts + [f"--overlay-image={variant.upper_image}:upper", variant.lower_image, "systemctl", "enable"] + services, check=True)

    # 7. generate /.genpack/ metadata (must run after everything that writes into
    #    the image: files/ is merged over the root and the artifact's build
    #    scripts and setup_commands can touch /.genpack too)
    logging.info("Generating metadata...")
    subprocess.run(["genpack-helper", "nspawn"] + nspawn_opts + [
                    f"--overlay-image={variant.upper_image}:upper",
                    *env_opts,
                    variant.lower_image, "genpack-generate-metadata"],
                    check=True)

    # 8. copy-up all runtime package files via overlayfs (must run last)
    logging.info("Triggering overlayfs copy-up for runtime package files...")
    subprocess.run(["genpack-helper", "nspawn"] + nspawn_opts + [
                    f"--overlay-image={variant.upper_image}:upper",
                    variant.lower_image, "genpack-copyup"],
                    check=True)

    # 9. copy /dev from lower into upper (device nodes cannot be copy-upped inside
    #    nspawn user namespace due to mknod restrictions; done on host side instead)
    logging.info("Copying /dev from lower image to upper image...")
    subprocess.run(["genpack-helper", "copyup-dev", variant.lower_image, f"{variant.upper_image}:upper"], check=True)

def upper_bash(variant):
    if not os.path.isfile(variant.upper_image):
        raise FileNotFoundError(f"Upper layer image {variant.upper_image} does not exist. Please run 'upper' first")
    logging.info("Running bash in the upper directory for debugging.")
    subprocess.run(["genpack-helper", "nspawn", f"--overlay-image={variant.upper_image}:upper", variant.lower_image, "bash"], check=True)

def pack(variant, compression=None):
    if not os.path.isfile(variant.lower_image):
        raise FileNotFoundError(f"Lower image {variant.lower_image} does not exist. Please run 'lower' first.")
    if not os.path.isfile(variant.lower_done):
        raise FileNotFoundError(f"Lower completion marker {variant.lower_done} does not exist. Please run 'lower' first.")
    if not os.path.isfile(variant.upper_image):
        raise FileNotFoundError(f"Upper layer image {variant.upper_image} does not exist. Please run 'upper' first.")
    #else

    merged_genpack_json = {}
    merge_genpack_json(merged_genpack_json, genpack_json, ["genpack.json"], ["outfile","variants"])

    name = genpack_json["name"]
    if variant is not None and variant.name is not None:
        name += f"-{variant.name}"
    outfile = merged_genpack_json.get("outfile", f"{name}-{arch}.squashfs")

    if compression is None:
        compression = genpack_json.get("compression", "gzip")

    if os.path.exists(outfile):
        logging.info(f"Output file {outfile} already exists, removing it.")
        os.remove(outfile)

    imageprefix = f"/mnt/host/{outfile.removesuffix('.squashfs')}"
    subprocess.run(
        ["genpack-helper", "nspawn", "--console=pipe", f"--extra-image={variant.upper_image}",
         variant.lower_image, "genpack-create-image", "/mnt/extra/upper", imageprefix,
         "--compression", compression],
        check=True
    )

def get_latest_mtime(*args):
    latest = 0.0
    for arg in args:
        if isinstance(arg, float): latest = max(latest, arg)
        elif isinstance(arg, str):
            if os.path.isfile(arg):
                latest = max(latest, os.path.getmtime(arg))
            elif os.path.isdir(arg):
                latest = max(latest, os.path.getmtime(arg), get_latest_mtime(*(os.path.join(arg, f) for f in os.listdir(arg) if os.path.exists(os.path.join(arg, f)))))

        elif isinstance(arg, list):
            latest = max(latest, get_latest_mtime(*arg))

    logging.debug(f"Latest mtime from {args} is {latest}")
    return latest

def create_archive():
    logging.info("Creating archive of the current directory...")
    name = genpack_json.get("name", os.path.basename(os.getcwd()))
    archive_name = f"genpack-{name}.tar.gz"
    if os.path.isfile(archive_name):
        logging.info(f"Archive {archive_name} already exists, removing it.")
        os.remove(archive_name)

    targets = []
    for json_file in GENPACK_JSON_FILES:
        if os.path.isfile(json_file):
            targets.append(json_file)
            break
    targets += [d for d in BUILD_INPUT_DIRS if os.path.isdir(d)]

    subprocess.run(["tar", "zcvf", archive_name] + targets, check=True)

    logging.info(f"Archive created: {archive_name}")
    return archive_name

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Genpack image Builder")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    parser.add_argument("--arch", choices=sorted(ELF_MACHINE.keys()), default=None, help="Target architecture for cross building (default: host architecture)")
    parser.add_argument("--overlay-override", default=None, help="Directory to override genpack-overlay")
    parser.add_argument("--independent-binpkgs", action="store_true", help="Use independent binpkgs, do not use shared one")
    parser.add_argument("--deep-depclean", action="store_true", help="Perform deep depclean, removing all non-runtime packages"  )
    parser.add_argument("--break-circular-deps", action="store_true", help="Force the circular dependency breaker even on an already-built lower image (normally it runs only on a freshly extracted one)")
    parser.add_argument("--parallel", action="store_true", help="Build multiple packages in parallel (--jobs and --load-average set to CPU count)")
    parser.add_argument("--makeopts", default=None, help="Set MAKEOPTS in the build container (e.g. \"-j4 --load-average=2.0\"). Independent of --parallel; useful to avoid OOM on memory-constrained builders")
    parser.add_argument("--compression", choices=["gzip", "xz", "lzo", "none"], default=None, help="Compression type for the final SquashFS image")
    parser.add_argument("--devel", action="store_true", help="Generate development image, if supported by genpack.json")
    parser.add_argument("--variant", default=None, help="Variant to use from genpack.json, if supported")
    parser.add_argument("action", choices=["build", "lower", "bash", "upper", "upper-bash", "upper-clean", "pack", "archive"], nargs="?", default="build", help="Action to perform")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="Command to run in the lower image when action is 'bash'")
    args = parser.parse_args()
    debug = args.debug
    logging.basicConfig(level=logging.DEBUG if debug else logging.INFO)

    if args.arch is not None and args.arch != arch:
        arch = args.arch
        work_dir = os.path.join(work_root, arch)
        cache_arch_dir = os.path.join(cache_root, arch)
        binpkgs_dir = os.path.join(cache_arch_dir, "binpkgs")
        logging.info(f"Cross building for {arch} on {host_arch}.")

    genpack_json, genpack_json_time = load_genpack_json()
    # reject a non-boolean here rather than in the upper phase, which is hours of
    # lower build away
    if "include_commit_id" in genpack_json and not isinstance(genpack_json["include_commit_id"], bool):
        raise ValueError("include_commit_id in genpack.json must be a boolean")
    if "name" not in genpack_json:
        genpack_json["name"] = os.path.basename(os.getcwd())
        logging.warning(f"'name' not found in genpack.json. using default: {genpack_json['name']}")  

    if not os.path.isfile(".gitignore"):
        with open(".gitignore", "w") as f:
            f.write("/work/\n")
            f.write("/*.squashfs\n")
            f.write("/*.img\n")
            f.write("/*.tmp\n")
            f.write("/*.iso\n")
            f.write("/*.tar.gz\n")
            f.write("/.vscode/\n")
        logging.info("Created .gitignore file with default settings.")
    
    if not os.path.isdir(".vscode"):
        os.mkdir(".vscode")
        if not os.path.isfile(".vscode/settings.json"):
            with open(".vscode/settings.json", "w") as f:
                f.write('{\n')
                f.write('  "files.exclude": {"work/": true, "*.squashfs": true}\n')
                f.write('  "search.exclude": {"work/": true, "*.squashfs": true}\n')
                f.write('  "python.analysis.exclude": ["work/"]\n')
                f.write('}\n')
            logging.info("Created .vscode/settings.json with default settings.")

    if args.action == "archive":
        create_archive()
        exit(0)

    overlay_override = args.overlay_override

    independent_binpkgs = args.independent_binpkgs or genpack_json.get("independent_binpkgs", False)
    deep_depclean = args.deep_depclean
    break_circular_deps = args.break_circular_deps
    parallel = args.parallel
    makeopts = args.makeopts
    if makeopts is not None and not makeopts.strip():
        parser.error("--makeopts must not be empty")

    variant = Variant(args.variant or genpack_json.get("default_variant", None))
    if variant.name is not None:
        available_variants = genpack_json.get("variants", {})
        if variant.name not in available_variants:
            raise ValueError(f"Variant '{variant.name}' is not available in genpack.json. Available variants: {list(available_variants.keys())}")

    # check if target-arch binaries can run on this host (no-op for native builds)
    check_cross_arch_executability()

    # check if genpack-helper is properly installed
    subprocess.run(["genpack-helper", "ping"], check=True)

    if args.command and args.action != "bash":
        parser.error("extra command arguments are only supported with the 'bash' action")

    if args.action == "bash":
        bash(variant, args.command)
        exit(0)
    elif args.action == "upper-bash":
        upper_bash(variant)
        exit(0)
    elif args.action == "upper-clean":
        raise ValueError("upper-clean is not implemented yet, use 'upper' and then remove upper directory manually.")
    #else

    def is_lower_outdated():
        if not os.path.exists(variant.lower_done): return False
        #else
        lower_done_mtime = os.path.getmtime(variant.lower_done)
        latest_mtime = get_latest_mtime(genpack_json_time, *BUILD_INPUT_DIRS_LOWER)
        if lower_done_mtime < latest_mtime:
            logging.info(f"Lower completion marker {variant.lower_done} is outdated, rebuilding lower layer.")
            return True
        world_mtime = subprocess.run(["genpack-helper", "nspawn", "--console=pipe", variant.lower_image, "stat", "-c", "%Y", "/var/lib/portage/world"], capture_output=True, text=True)
        if world_mtime.returncode != 0:
            logging.error("Failed to get world file mtime. rebuilding lower layer.")
            return True
        #else
        if lower_done_mtime < int(world_mtime.stdout.strip()):
            logging.info(f"Lower completion marker {variant.lower_done} is older than world file, rebuilding lower layer.")
            return True
        #else
        return False

    if args.action in ["build", "lower"]:
        if is_lower_outdated() or (args.action == "lower" and os.path.exists(variant.lower_done)):
            os.remove(variant.lower_done)
        lower(variant, args.devel)
    if args.action in ["build", "upper"]:
        upper(variant)
    if args.action in ["build", "pack"]:
        pack(variant, args.compression)
