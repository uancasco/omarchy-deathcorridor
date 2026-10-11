"""deathcorridor_gpu: GPU numbers for AMD and Intel (NVIDIA goes through nvidia-smi, see deathcorridor).

Reads only what the Linux kernel publishes, no vendor tool:
  * whole GPU, AMD:        /sys/class/drm/card*/device/{gpu_busy_percent, mem_info_vram_used, mem_info_vram_total}
  * per process, any DRM driver that reports usage (amdgpu, i915, xe, ...): /proc/<pid>/fdinfo/<fd> of the open /dev/dri files,
    the documented "drm-usage-stats" keys: drm-engine-<name> (busy nanoseconds), drm-memory-vram / drm-total-vram* / drm-total-local* (memory).
Nothing happens (and nothing is scanned) on a machine whose only GPU is NVIDIA.
"""
import os, re, time

SYS_DRM, PROC = "/sys/class/drm", "/proc"
DRIVERS = {"amdgpu", "radeon", "i915", "xe", "nouveau", "panfrost", "panthor", "msm", "v3d", "lima", "etnaviv"}
UNITS = {"": 1, "kib": 1, "mib": 1024, "gib": 1024 * 1024, "b": 1 / 1024}


def _cards():
    out = []
    try: names = sorted(os.listdir(SYS_DRM))
    except OSError: return out
    for n in names:
        if not re.fullmatch(r"card\d+", n): continue
        dev = os.path.join(SYS_DRM, n, "device")
        try: drv = os.path.basename(os.readlink(os.path.join(dev, "driver")))
        except OSError: continue
        out.append((n, dev, drv))
    return out


def usable():
    """True when some GPU here is not NVIDIA-proprietary and its driver can report usage."""
    return any(drv in DRIVERS for _, _, drv in _cards())


def _int(path):
    try: return int(open(path).read().strip())
    except (OSError, ValueError): return None


def totals():
    """(util %, VRAM used MB, VRAM total MB) of the first AMD card that exposes it, else None."""
    for _, dev, drv in _cards():
        busy, used, total = (_int(os.path.join(dev, f)) for f in ("gpu_busy_percent", "mem_info_vram_used", "mem_info_vram_total"))
        if busy is not None and total:
            return (busy, round((used or 0) / 1048576), round(total / 1048576))
    return None


def _kib(value):
    m = re.match(r"\s*(\d+)\s*([A-Za-z]*)", value)
    if not m: return 0
    return int(int(m[1]) * UNITS.get(m[2].lower(), 1))


def parse_fdinfo(text):
    """-> dict(client=(pdev, id), engines={name: ns}, vram_kib=int) for a DRM fdinfo file, or None if it is not one."""
    kv = {}
    for line in text.splitlines():
        k, _, v = line.partition(":")
        if k.startswith("drm-"): kv[k.strip()] = v.strip()
    if "drm-driver" not in kv: return None
    engines = {k[len("drm-engine-"):]: int(re.match(r"\d+", v)[0]) for k, v in kv.items()
               if k.startswith("drm-engine-") and not k.startswith(("drm-engine-capacity-", "drm-engine-curr-freq", "drm-engine-max-freq")) and re.match(r"\d+", v)}
    vram = 0
    for k, v in kv.items():
        if k == "drm-memory-vram" or re.fullmatch(r"drm-total-(vram\d*|local\d*)", k): vram = max(vram, _kib(v))
    return dict(client=(kv.get("drm-pdev", ""), kv.get("drm-client-id", "")), engines=engines, vram_kib=vram)


class PerProcess:
    """Call sample() about once a second. -> {pid: (busy %, VRAM MB)} for your processes that use a DRM GPU."""
    def __init__(self):
        self.prev = {}                     # (pid, client) -> (busiest engine ns, time)

    def sample(self, uid=None):
        uid = os.getuid() if uid is None else uid
        now, out, seen = time.time(), {}, {}
        try: pids = [d for d in os.listdir(PROC) if d.isdigit()]
        except OSError: return out
        for d in pids:
            fddir = f"{PROC}/{d}/fd"
            try:
                if os.stat(f"{PROC}/{d}").st_uid != uid: continue
                fds = os.listdir(fddir)
            except OSError: continue
            clients = {}
            for fd in fds:
                try:
                    if not os.readlink(f"{fddir}/{fd}").startswith("/dev/dri/"): continue
                    info = parse_fdinfo(open(f"{PROC}/{d}/fdinfo/{fd}").read())
                except OSError: continue
                if info: clients[info["client"]] = info             # one client can hold several fds: count it once
            if not clients: continue
            pid, busy, vram = int(d), 0.0, 0
            for client, info in clients.items():
                ns = max(info["engines"].values(), default=0)
                key = (pid, client); seen[key] = (ns, now)
                if key in self.prev:
                    p_ns, p_t = self.prev[key]
                    if now > p_t: busy = max(busy, (ns - p_ns) / ((now - p_t) * 1e9) * 100)
                vram += info["vram_kib"]
            out[pid] = (min(100.0, max(0.0, busy)), round(vram / 1024))
        self.prev = seen
        return out
