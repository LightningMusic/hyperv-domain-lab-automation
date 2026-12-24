# Hyper-V Domain Lab Automation

A Python + PowerShell tool that builds a small, all-Windows **Active Directory lab** ("ACME")
on Hyper-V from one JSON file: unattended OS installs, a NAT router, a domain controller with
DNS and DHCP, a domain-joined Windows 11 workstation, users, shares and a baseline GPO. It can
audit the host before building, verify the result afterwards, and tear everything down safely.

It is built to be **safe to run on a machine you care about**: the lab lives on a private
virtual switch, never changes the host's network, and only ever touches objects it created.

## Status

| Area | State |
|---|---|
| Unattended install of Server 2022 (router, DC) and Windows 11 (workstation) | Proven on real VMs |
| Router with NAT to the internet (RRAS, uplink through Hyper-V's Default Switch) | Proven; a lab client reaches the internet through it |
| AD forest, DNS (forwarders, reverse zone), DHCP (authorized scope, reservation) | Proven |
| OUs, users, shares on a data volume, domain join, baseline GPO | Proven |
| `preflight`, `destroy`, `doctor`, ownership/containment checks | Proven; covered by offline tests |
| `verify` (compares the Hyper-V side and the running lab with the config) | Proven live (2026-12-24), on a fresh rebuild: 61 checks, everything passed except the workstation's Windows license, which only needed `activate` (see below) |
| Full `build` from scratch, standard profile, with generated per-build passwords, the Remote Desktop phase and the latest Windows 11 evaluation ISO | **Proven live (2026-12-24)**: 51 minutes with golden images off, all phases passed (24 minutes on the golden images, see below) |
| `activate` (activates the lab's evaluation Windows online) | Proven live (2026-12-24): the workstation went from license status 5 to 1 (90 days). The build now runs it at its end |
| `start`, `stop`, `snapshot`, `snapshots`, `restore`, `snapshot-delete` | Proven live (2026-12-24), including `restore` of a running VM and a check that a file and an AD OU created after the snapshot were gone afterwards |
| Golden images (`golden build/verify/status/delete`), **on** for the two Server images | **Proven live (2026-12-24)**: the Server Core and Server Desktop images built and verified, and a full lab `build` on them (router and domain controller as differencing disks, workstation installed from the ISO) took **24 minutes instead of 51** and `verify` passed 61 of 61. The Windows 11 image **cannot be built yet**: its offline work VM cannot activate, so a valid fresh evaluation reads as expired there (see [install_media/README.md](install_media/README.md)); the shipped config leaves it out |
| `validate` (config file checks) | Done; the shipped config validates clean and every rule has a test |
| Per-build generated passwords (nothing secret in the config or git) | **Proven live (2026-12-24)**: a fresh build generated them, every phase signed in with them, and `verify` passed |
| Storage server (`AcmePDC02`: pools/RAID, backup, failure simulation) | Code exists, **not wired into `build`** |
| Resource profiles (`profiles`, `resize`, `--profile small`: the lab in about 10 GB of free RAM instead of 18) | Written and unit-tested; **not yet run on real VMs** |
| Security baseline (hardening GPOs: SMB signing, NTLMv2, firewall, LDAP signing, logging; advanced audit policy; `baseline`, `baseline apply`, checked by `verify`) | Written and unit-tested; **ships OFF, pending a live test.** Plan: turn it on by default once a build with it on passes `verify` |
| Remote Desktop on the domain controller and workstation (`remote_desktop` in the config) | **Proven live (2026-12-24)**: both machines allow it with NLA, the firewall open and port 3389 listening, and `verify` checks it |
| Several independent labs on one host (`labs`, `new-lab`, `--lab NAME`: one lab per student) | Written and unit-tested (names, state, tags and clashes are kept apart); **not yet run on real VMs**: it needs two labs built side by side |

"Proven" means it ran end to end on a Hyper-V host and the result was inspected by hand.

## What it builds

```
 host ── Default Switch ──[Uplink]  AcmeRtr01 (Server 2022 Core, RRAS NAT)  [Lab]──┐
         (Hyper-V's own NAT)        192.168.4.1                                    │
                                                                                   │  AcmeBusiness
        ┌──────────────────────────────────────────────────────────────────────────┘  (PRIVATE switch,
        │                                                                              no host adapter)
   AcmePDC01  Server 2022 (desktop)          AcmeWks1001  Windows 11 Enterprise
   192.168.4.3  AD DS, DNS, DHCP, file       DHCP lease 192.168.4.100, domain-joined
   shares on a separate data disk (E:)
```

Domain `ad.acme.edu` (NetBIOS `ACME`), subnet `192.168.4.0/24`; OUs, users, shares, DHCP scope
and GPO settings all come from [`ACME_Automation_Steps.json`](ACME_Automation_Steps.json).

## Requirements

* Windows 10/11 **Pro or Enterprise** with **Hyper-V** enabled, virtualization on in the BIOS
* An **elevated** prompt (the tool refuses to run otherwise); your account in *Hyper-V Administrators*
* Python 3.10+ (developed and tested on 3.12)
* About 18 GB of free RAM (the lab's VMs use 10 GB, plus 8 GB headroom for the host) and 80 GB of free
  disk (the full lab measured 38 GB on disk). Both thresholds are in the config under `preflight`, and
  `preflight` tells you exactly what is short. **Less RAM than that?** The `small` profile needs about
  10 GB free: see [A smaller lab](#a-smaller-lab-resource-profiles)
* Evaluation ISOs from the [Microsoft Evaluation Center](https://www.microsoft.com/evalcenter/),
  saved in `install_media/` (they are gitignored; see [install_media/README.md](install_media/README.md))

> **Evaluation Windows has to activate online.** A fresh Windows 11 evaluation reads as *expired* (license
> status 5) until it has activated, which it does through the router's NAT; the build does it at its end and
> `python main.py activate` does it for a lab that is already built. Checked live with the newest ISO
> Microsoft publishes (Enterprise 26H2, build 26300.9457). A *really* expired evaluation (an old ISO, or
> past its 90 days) makes Windows shut the VM down about hourly; the final validation and `verify` check each
> VM's license. Details: [install_media/README.md](install_media/README.md).

## Quick start

```powershell
git clone https://github.com/LightningMusic/hyperv-domain-lab-automation.git
cd hyperv-domain-lab-automation
python -m venv .venv ; .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

python main.py preflight          # read-only audit of the host; changes nothing
python main.py build              # stand the lab up (about 24 minutes on the golden images, the shipped setting; the very first build also makes them, about 15 minutes more. About 50 minutes with golden images off)
python main.py credentials        # show the passwords generated for this build
python main.py verify             # check the running lab against the config
python main.py destroy --dry-run  # preview teardown
python main.py destroy            # remove the lab (asks you to type the ownership tag)
```

A failed build can simply be re-run: every step is idempotent and picks up where it stopped.

## Commands

| Command | What it does |
|---|---|
| `validate` | Reads the config file only (no host needed) and reports mistakes: addresses outside the subnet, gateway/DNS that do not match the router/DC, duplicate names or IPs, OUs listed before their parent, users in OUs that do not exist, a workstation that is not defined... Exit 1 on any error; `preflight` and `build` run it first |
| `labs` | Reads the config files only. Lists the labs on this host (the default one and `labs/<lab>.json`), what each needs and whether it is built, and any VM, switch or lab id that two of them share. Exit 1 on a clash |
| `new-lab NAME` | Writes `labs/NAME.json`: a copy of the default lab with its own VM names, switch, domain and lab id (`--dry-run` previews). Never overwrites a file, and refuses a name that would clash. See "Several labs on one host" |
| `preflight` | Read-only host audit: config consistent, Hyper-V running, ISOs present, disk, RAM, VM specs meet OS minimums, no name/switch collisions, lab subnet free on the host |
| `build` | Runs preflight, then: VMs, networking and NAT, AD, DNS, DHCP, OUs and users, shares, domain join, Remote Desktop, GPO, security baseline (off by default), final checks |
| `build --only router` | Smoke test of just the network core: private switch + router VM + NAT |
| `verify` | Read-only. On the Hyper-V side: hardware matches the config, **every NIC is on the private lab switch (only the router also has the uplink)**, no install media left mounted, memory capped. Inside the running VMs: services, AD, DNS, DHCP, shares, GPO, domain join, internet through the router, license. Exits 1 on any failure. Never starts a VM |
| `credentials` | Prints the generated lab passwords (the only command that ever shows them) |
| `activate` | Asks each **running** lab VM to activate its evaluation Windows online (`slmgr /ato`; never re-arms or changes a key). A fresh Windows 11 evaluation reads as expired until it has; the build runs this at its end |
| `baseline [apply]` | `baseline` lists what the security baseline sets and why (read-only, no host needed); `baseline apply` puts it on a lab that is built and running. The baseline ships **off** until a live build has proven it: with `security_baseline.enabled` true the build applies it and `verify` checks it |
| `profiles` | Read-only. What each resource profile needs (`standard`, `small`...), which of them fit the free RAM right now, and whether the lab that is built has the size the active profile asks for |
| `resize [--profile NAME]` | Gives a **stopped** lab the memory sizes of a profile: memory only, nothing is rebuilt or deleted (`--dry-run` previews) |
| `start [--no-wait]` | Starts the lab in dependency order (router, domain controller, workstation) and waits for each guest's role to be up; refuses if free RAM is short (and says which profile would fit) |
| `stop [--force]` | Stops it in the reverse order with a graceful guest shutdown (`--force` powers off) |
| `snapshot NAME` | A checkpoint of every lab VM taken together (all running or all off), tagged as this lab's |
| `snapshots` | Lists the snapshot sets and whether each is complete |
| `restore NAME` | Rolls every lab VM back to a snapshot; everything done since is lost, so you type the name to confirm |
| `snapshot-delete NAME` | Deletes a snapshot set |
| `golden status` | The golden images (see below) and whether each is built, ready or out of date |
| `golden build [IMAGE]` | Installs Windows once in an offline work VM, runs Sysprep, keeps the disk read-only in `golden/` (`--force` rebuilds; refused while a VM is built on the image) |
| `golden verify [IMAGE]` | Boots a throwaway VM from an image and checks it comes up unattended, licensed, as a differencing disk on the image; then removes it |
| `golden delete IMAGE` | Removes an image (refused while a VM is built on it) |
| `status` | The lab's VMs (only objects this tool owns) |
| `destroy [--dry-run] [--yes]` | Removes the lab's VMs, switch, disks, generated files and generated passwords |
| `doctor` | Repairs: clears broken ("ghost") VM records left by failed builds, and re-adopts the lab's own switch if a host reboot cleared its ownership note |
| `reset` | Forgets the build checkpoint |
| `rebuild` | `destroy`, then `build` |

Run `python main.py` with no command for an interactive prompt (every flag works there too).
`--ram-headroom-gb N` overrides the RAM kept free for the host for one run, `--profile NAME` picks a
resource profile for one run, `--lab NAME` works on the lab in `labs/NAME.json` instead of the default
one (`--config PATH` names a config file directly), and `--dry-run` previews `destroy`, `start`, `stop`,
`snapshot`, `restore`, `snapshot-delete`, `resize` and `new-lab`.

Snapshot rules: only checkpoints named `hvlab:<lab>:NAME` are ever listed, restored or deleted (a
checkpoint you made by hand in Hyper-V Manager is invisible to the tool), and a set must exist on all
three VMs to be restorable.

### A class session

```powershell
python main.py build                  # once, before term (about 24 minutes; the first time it also builds the golden images)
python main.py snapshot baseline      # known-good starting point
python main.py stop                   # end of the first session

python main.py start                  # each class
python main.py restore baseline       # when students have broken it
python main.py destroy                # end of term
```

### Several labs on one host (one per student)

A lab is one config file: `ACME_Automation_Steps.json` is the default lab, and every other lab is
`labs/<lab>.json`. `new-lab` makes one; `--lab` says which lab a command works on.

```powershell
python main.py new-lab s01 --dry-run   # what it would create: S01Rtr01, S01PDC01, S01Wks1001, switch S01Business, ad.s01.edu
python main.py new-lab s01             # writes labs/s01.json (gitignored: lab configs are per host)
python main.py labs                    # every lab on the host, what each needs, any clash

python main.py --lab s01 validate
python main.py --lab s01 preflight
python main.py --lab s01 build         # the same build, for that lab only
python main.py --lab s01 stop
python main.py --lab s01 destroy       # removes s01's objects and nothing of any other lab
```

What keeps the labs apart:

* **Names.** Each lab has its own VM names, its own Private switch and its own lab id, and `validate`,
  `preflight` and `build` refuse a lab that shares one with another lab on the host (the tool finds VMs by
  name, and the lab id is the ownership tag).
* **Ownership.** Every Hyper-V object carries its lab's tag (`hvlab:<lab>`) and the allowlist is that
  lab's own names, so `destroy` on one lab cannot see, let alone remove, another's VMs or switch.
* **State.** Each lab has its own ownership manifest (`state/<lab>/`), build checkpoint (`logs/<lab>/`) and
  generated passwords (`.secrets/<lab>.json`; `credentials` shows the active lab's). The default lab keeps
  `state/` and `logs/` where they have always been.
* **Network.** Each lab has its own Private switch, so labs cannot reach each other and can reuse the same
  addresses (the new lab keeps 192.168.4.0/24). Only each lab's router has an uplink NIC, on Hyper-V's
  Default Switch; nothing on the host's network changes.
* **Shared on purpose:** the install ISOs, the `golden/` images (one 15 GB image serves every lab) and the
  `LabVMs/` folder (each VM has its own folder named after it; `destroy` removes only its own and the shared
  folder only when it is empty). A golden image is not rebuilt or deleted while *any* lab's VM is built on it.

Things to know:

* **Memory is the limit.** Each lab needs the memory its profile asks for (10 GB of VMs for `standard`, 7 GB
  for `small`); `labs` adds up the total. `start` and `build` check the host's free RAM, which already
  counts the labs that are running, so start only as many labs as fit.
* **One session, one lab.** The lab is chosen when the program starts (`--lab NAME`), because it reads that
  lab's names then. In interactive mode a command that names a different lab is refused; start the tool again.
* Not yet run on real VMs: the separation is covered by offline tests, and a live test needs two labs built
  side by side.

### A smaller lab (resource profiles)

The standard lab needs about 18 GB of *free* RAM. A laptop in a classroom, or a PC with a browser and an
editor open, often has 7-16 GB. A **resource profile** is a named set of VM memory sizes (per role) and a
host reserve, defined in the config:

```powershell
python main.py profiles                  # what each profile needs, and which fit the free RAM right now
python main.py build --profile small     # a new lab at that size (router 1 GB, DC 2 GB, workstation 4 GB)
python main.py stop ; python main.py resize --profile small    # shrink a lab that is already built
python main.py start --profile small     # or set "resource_profile": "small" in the config for good
```

| Profile | VMs | Host reserve | Needs free |
|---|---|---|---|
| `standard` | router 2 GB + domain controller 4 GB + workstation 4 GB = 10 GB | 8 GB | 18 GB |
| `small` | router 1 GB + domain controller 2 GB + workstation 4 GB = 7 GB | 3 GB | 10 GB |

* The floors are the operating systems' own and cannot be configured away: Windows 11 needs 4 GB, a
  Server with a desktop 2 GB. `validate` refuses a profile below them. That is why the workstation is the
  same 4 GB in both profiles; the savings come from the servers.
* `resize` changes **memory only**, only on VMs this lab owns, and only while they are off (Hyper-V refuses
  otherwise). It never touches disks. Any VM that cannot be changed stops the whole thing before anything
  is changed. Snapshots remember the memory size they were taken at, so take a new `baseline` after resizing.
* `start`, `preflight` and `verify` use a VM's *actual* configured memory, so a lab built as `standard`
  but run with `--profile small` is reported honestly, with the command that fixes it.
* A smaller lab is slower: a 2 GB domain controller is fine for a class exercise, not for a crowd.
  Not yet run on real VMs: the 2 GB domain controller is exactly the documented minimum for a Server with a
  desktop (the router's 1 GB is above Server Core's), so expect it to be tight with many users. Everything
  that decides what fits, and what `resize` would do, is unit-tested.

### Remote Desktop

`"remote_desktop": {"enable": true, "roles": ["domain_controller", "workstation"]}` in the config (it
used to be read by nothing, so RDP was never turned on). The build now has a **Remote Desktop** phase,
after the domain join, that on each listed machine: allows RDP connections, **requires Network Level
Authentication**, opens the built-in "Remote Desktop" firewall rules (addressed by resource id, so it works
on any Windows language), makes sure the service runs, and checks that something is listening on port
3389. `verify` checks the same on each machine.

* **Never on the router.** It is the lab's only door to the outside (its Uplink NIC is on the Default
  Switch), and `validate` refuses `"router"` in `roles`.
* **Connect from one lab machine to another** (`mstsc /v:AcmePDC01` from the workstation). The lab switch is
  private, so the host has no network route to the VMs, by design.
* **Only administrators may sign in** at first. Putting a user such as `SecTest` into the local *Remote
  Desktop Users* group is a good first class exercise.
* NLA is set by this phase itself, so it does not depend on the security baseline (which also requires it).
  `"enable": false` turns the phase off. Proven live on 2026-12-24 (both machines listening on 3389;
  nobody has yet signed in over RDP between the VMs as a hands-on test).

### The security baseline (hardening as Group Policy)

> **Off by default, pending a live test.** It is written and unit-tested but has never run on real VMs, so
> it ships with `"security_baseline": {"enabled": false}`. To try it, set `enabled` to `true` and build (or
> run `python main.py baseline apply` on a lab that is built and running), then `python main.py verify`.
> **Once a build with it on passes `verify`, the plan is to ship it on by default** (it is on the roadmap in
> [Project-Overview.txt](Project-Overview.txt)). While it is off, `build` skips it, `verify` does not expect
> it, and `baseline` still lists everything it would do.

With it on, the build adds two GPOs and an audit policy after the base policy, all listed in one table in the code
([`infrastructure/security_baseline.py`](infrastructure/security_baseline.py)) so that what is applied,
what `verify` expects and this page cannot drift apart:

* **`ACME Security Baseline - Computers`**, linked to the domain root (every domain computer), and
  **`ACME Security Baseline - Domain Controllers`**, linked to the Domain Controllers OU. Every value is
  a registry-backed policy set with `Set-GPRegistryValue`, the mechanism that already delivers the logon banner.
* **Advanced audit policy**, set on each domain computer by subcategory GUID with `auditpol` (a GPO can
  carry audit policy only as a file in SYSVOL, which is easy to get subtly wrong; the setting is read back
  by `verify`). The domain-controller-only subcategories go to the DC only.

```powershell
python main.py baseline            # list every setting and why it is there (read-only, no host needed)
python main.py baseline apply      # put it on a lab that is already built and running
python main.py verify              # checks the GPOs, their links, their values, what is IN EFFECT on the VMs, and the audit policy
```

| Id | What it does |
|---|---|
| `smb1-off` | SMB version 1 off, server and client |
| `smb-signing` | SMB signing required, server and client |
| `smb-no-guest` | SMB clients refuse insecure guest logons |
| `llmnr-mdns-off` | LLMNR and mDNS name lookups off |
| `firewall-on` | Windows Firewall on in every profile, inbound blocked by default |
| `firewall-logging` | Dropped packets are logged (16 MB) |
| `rdp-nla` | Remote Desktop needs NLA and high encryption |
| `ntlmv2-only` | NTLMv2 only (LAN Manager level 5) |
| `no-lm-hash` | LM password hashes are never stored |
| `wdigest-off` | No plain-text passwords in memory via WDigest |
| `anonymous-restricted` | Anonymous users cannot list accounts and shares |
| `secure-channel` | The domain secure channel must be signed or sealed, strong key |
| `ldap-signing` | Domain controllers require LDAP signing (DC GPO) |
| `zerologon-enforced` | Zerologon (CVE-2020-1472) protection enforced (DC GPO) |
| `autorun-off` | AutoRun off for every kind of drive |
| `uac-admin-consent` | Administrators confirm elevation on the secure desktop |
| `ps-script-block-logging` | PowerShell script blocks are logged |
| `process-command-line` | Process-creation events include the command line |
| `security-log-size` | The Security event log holds 192 MB |
| `audit-subcategories` | Audit subcategory settings override the legacy category settings |
| `audit-policy` | The whole advanced-audit set (credential validation, logon, account management, process creation ...) |

* **Turn a setting off for an exercise** (SMB signing off, to demonstrate relaying) by listing its id in
  `"security_baseline": {"skip": [...]}`; `validate` rejects an id that does not exist, and `verify` then does
  not expect it. A setting that cannot be applied stops the build and names the id to skip.
  Skipping applies at build/`baseline apply`; it does not remove a value an earlier run already put on a lab.
* **Deliberately left out:** renaming the built-in Administrator (this tool signs in as it), LSA protection
  (it blocks the credential-theft tools a security class wants to demonstrate), and anything that closes a
  port a lab role needs. The router is not domain-joined and gets none of this.
* Because it has not run on real VMs, the first live build may find settings that need adjusting (that is
  what `skip` is for: a value that cannot be applied stops the build and names the id to skip).

### Golden images (rebuild in minutes, not an hour)

Installing Windows is most of a build's time. With golden images, Windows is installed **once** per
flavour in an offline work VM, generalized with Sysprep, and kept read-only in `golden/`; every lab VM is
then a *differencing disk* over it that first-boots with its own name and its own generated password and
stores only what it changes.

```powershell
# in ACME_Automation_Steps.json (as shipped):
#   "golden_images": { "enabled": true, "images": ["server-core", "server-desktop"] }
python main.py golden build           # once: the images the lab uses (about 7 min each for the Server images)
python main.py golden verify          # boots a throwaway VM from each image and checks it (80-94 s for a Server image)
python main.py build                  # about 24 minutes. (Without the images built first, build makes them.)
python main.py destroy ; python main.py build     # a fresh lab for the next class, fast
```

Measured on a real host (2026-12-24): a Server image installs and captures in 7 minutes, and a VM made from
it is up with its own name and password in 80-94 seconds. A whole lab `build` on the two Server images took
24 minutes instead of 51 (router and domain controller as differencing disks of 1.7 and 2.3 GB, the
workstation installed from the ISO), and `verify` passed all 61 checks.

`images` says which images the lab uses; a VM whose image is not listed installs Windows from the ISO as it
does with golden images off. The shipped config **leaves out `client`** (Windows 11): its offline work VM
cannot activate, and a fresh Windows 11 evaluation reads as expired until it does (see
[install_media/README.md](install_media/README.md)), so that image cannot be built yet and the workstation
installs from the ISO. Add `"client"` to the list once it can be.
An interrupted image build resumes when you run the same command again (the work VM's throwaway password
is kept in `.secrets/` until the image is captured).

* Set `"enabled": false` and nothing changes: every VM installs Windows from the ISO. The work VMs have
  reserved names, carry the ownership tag and have **no network at all**; the throwaway password used to
  build an image exists only in memory.
* An image built from an older ISO is reported as out of date (still usable); one that is too small for the
  config, or the wrong edition, is refused until rebuilt. Images are never rebuilt or deleted while a VM is
  built on them, and `destroy` leaves them alone.
* `golden/` is gitignored (it contains Windows). Copy it to another host and its VMs build there too.
* A differencing disk cannot be larger than its parent, so an image's disk is as large as the biggest
  `disk_gb` of any VM that uses it (disks are dynamic: the size is a cap, not space used).

## Safety model

* **Private by construction.** The lab switch is `Private`: no host adapter, no host IP, no host NAT,
  nothing bridged to a physical NIC. Only the router reaches the internet, through its own second NIC on
  Hyper-V's built-in Default Switch. The tool makes **no change to the host's network**.
* **Only touches what it owns.** A VM or switch is acted on only if its name is in the config **and** its
  Hyper-V Notes carry the lab's ownership tag (`hvlab:<lab_id>`). The check runs on the host and returns
  only a yes/no, so other labs' notes never enter the logs. Anything else with a matching name is
  reported and left alone. Created objects are also recorded in `state/manifest.json`, which also holds the
  switch's GUID: Hyper-V clears a virtual switch's notes when the host reboots (VM notes survive), so a
  switch counts as ours if it has the tag **or** its recorded GUID.
* **No secrets in git.** `build` generates a random administrator password, a Directory Services restore-mode
  password and one per lab user (readable, no characters that upset PowerShell/XML) into `.secrets/<lab>.json`,
  which is gitignored and restricted to your Windows account. A resumed build reuses them; `destroy` removes
  them; the answer-file ISO and XML that carry the administrator password are deleted as soon as each
  install finishes; every known password is masked in logs. A literal password in the config still works
  (e.g. fixed student accounts) but preflight warns that it is public once committed.
* **Contained in its folder.** Every path in the config must resolve inside the project; disks are only
  ever deleted from inside it.
* **Memory is capped.** Each VM's Dynamic Memory maximum is the `ram_gb` in the config (Hyper-V's default
  is 1 TB), so one runaway guest cannot take the host's RAM. `verify` checks it, and checks the isolation
  claims above on the Hyper-V side, not only from inside the guests.
* **Teardown is deliberate.** `--dry-run` shows the plan; the real run needs the ownership tag typed back.
* **Secrets in logs are masked** (`ConvertTo-SecureString` arguments and unattend passwords).

## How it works

* **Unattended install:** per-VM `autounattend.xml` (UEFI/GPT layout, image index, computer name) is
  packed into a small ISO with IMAPI2 and mounted next to the Windows media; the "press any key to boot
  from DVD" prompt is answered through the Hyper-V keyboard. Media is ejected once the install finishes,
  so a restarted VM can never boot back into Setup.
* **Talking to guests:** PowerShell Direct over VMBus, so no guest networking is needed. A promoted domain
  controller only accepts `ACME\Administrator`; the tool tries both forms and remembers which works.
* **Reboots:** role installs (Routing, AD DS) and the domain join restart the guest *from the host* and wait
  for the guest's boot time to change, rather than restarting inside a session the reboot would cut.
* **NICs:** Hyper-V consistent device naming gives guest adapters stable names (`Lab`, `Uplink`).

## Testing

```powershell
pip install -r requirements-dev.txt
python -m pyflakes core domain infrastructure utils tests config_loader.py main.py
python -m unittest discover -s tests -t . -v
```

The tests are **offline** (no Hyper-V, no VMs): containment and ownership rules, teardown planning,
preflight checks, the config validator (one mutation per rule), the unattend XML, credential fallback,
DHCP/DN logic, the golden-image build/resume/verify flows against a fake Hyper-V, the installer start-up
retry, the start/stop/snapshot/restore planning, and the `verify` evaluators against canned guest output
(with a mutation test for each kind of drift). Several of them pin down bugs that only a live run could find
(see Project-Overview.txt). Every `.ps1` in `scripts/` is
syntax-checked with PowerShell's own parser, must carry a header saying where it runs, may not embed a
password, and the read-only probes may not contain a state-changing cmdlet; the script loader fails loudly
on a missing or misspelled placeholder. GitHub Actions runs lint and
the tests on every push and pull request ([.github/workflows/ci.yml](.github/workflows/ci.yml)). The live
build and `verify` are run by hand on a Hyper-V host.

## Project layout

```
main.py                    command-line entry point
config_loader.py           config access; paths must stay inside the project
ACME_Automation_Steps.json the lab definition (VMs, domain, OUs, users, shares, DHCP, GPO)
core/
  ownership.py             ownership tags, name allowlist, manifest, containment checks
  preflight.py             read-only host audit
  hyperv_manager.py        VM lifecycle, unattend ISOs, PowerShell Direct, reboots
  network_config.py        router (RRAS NAT), DC and client networking
  environment_builder.py   the build pipeline
  verify.py                `verify`: probes + evaluators
  lifecycle.py             start / stop / snapshot / restore
  golden.py                golden images: build, check, delete, status
  profiles.py              resource profiles: what fits the free RAM, `resize`
  labs.py                  several labs on one host: `labs`, `new-lab`, clash checks
  config_check.py          `validate`: catches config mistakes before a build
  teardown.py              `destroy` and `doctor`
  credentials.py           per-build generated passwords (.secrets/, never in git)
domain/                    AD install, DHCP, DNS records, OUs, users, DN helpers
infrastructure/            domain join, shares, baseline GPO, Remote Desktop, security baseline (off by default)
                           (+ storage/failure-simulator code, not yet wired)
scripts/                   the PowerShell, as real .ps1 files:
  host/                      runs on the Hyper-V host (create VMs, host facts, ISO builder ...)
  guest/                     runs inside a lab VM and changes it (router, DC and client networking, data volume)
  probes/                    runs inside a lab VM for `verify`; read-only (a test enforces it)
utils/                     PowerShell runner (secret masking, timeouts), script loader, logging, checkpoint
tests/                     offline unit tests
install_media/             put the evaluation ISOs here (gitignored)
labs/                      the configs of additional labs, made by `new-lab` (gitignored)
```

## Known limitations

* A lab built before generated passwords existed (old built-in password) is refused by preflight; `destroy`
  and rebuild it. (A lab built before the memory cap existed gets a `verify` warning; a rebuild fixes it.)
* A fresh evaluation Windows is in its ~10-day out-of-box grace period until it can reach the internet to
  activate; golden-image work VMs are offline by design, and `verify` reports a lab VM in that state as a
  warning, not a failure.
* The built-in Administrator is not renamed, and drive mappings and wallpaper are not applied: the tool
  signs in as that account, and real drive maps need Group Policy Preferences.
* The GPO that is always applied is a small baseline (account policy, logon banner, inactivity timeout). The
  hardening security baseline is written but ships **off** until a live build has proven it (see above), and
  is still not a full CIS / Microsoft baseline.
* `AcmePDC02` (storage) is defined in the config but not built.
* Several labs on one host is unit-tested but has not been run live; the tool starts and builds one lab per
  session, and the labs share the host's memory and disk.

## Disclaimer

For lab and educational use. Evaluation software is subject to Microsoft's evaluation license terms.
