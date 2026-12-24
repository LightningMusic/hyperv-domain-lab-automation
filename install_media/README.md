# install_media

Drop the evaluation ISOs here. Everything in this folder except this file is
gitignored; ISOs are never committed.

Expected files:

| File                                   | Used for                                          |
|----------------------------------------|---------------------------------------------------|
| `SERVER2022_EVAL_x64FRE_en-us.iso`     | Router, domain controller, storage server         |
| `Windows_11_Eval.iso`                  | Workstation                                       |

The Microsoft evaluation ISOs come from the Microsoft Evaluation Center.

## Evaluation Windows has to ACTIVATE online

The Windows 11 and Server evaluations are 90 / 180 day trials that need no product key,
but they have to activate once, over the internet. In the lab that happens through the
router's NAT. The build does it at its end (`python main.py activate` does it for a lab
that is already built and running).

**A fresh Windows 11 Enterprise Evaluation looks expired until it has activated.** Checked
live on 2026-12-24 with the newest one Microsoft publishes (Windows 11 Enterprise 26H2,
build 26300.9457, from the Evaluation Center): right after install it reports license
status 5, "grace time expired" (0xC004F009), with no evaluation end date, even though the
clock is right. One `slmgr /ato` from a VM that reaches the internet printed "Product
activated successfully" and the status became 1 with 90 days. (An earlier conclusion that
this ISO "installs already expired" was wrong: it was drawn from an offline build VM, which
cannot activate.) Server evaluations instead start in a ~10 day grace period (status 2).

| Status | Meaning | What to do |
|---|---|---|
| 1 | licensed (an activated evaluation, inside its period) | good |
| 2 | out-of-box grace, days left (Server) | fine; it activates itself or with `python main.py activate` |
| 5 | notification mode / grace expired | on a **fresh** Windows 11 install: not activated yet, run `python main.py activate` with the lab running. If it **still** reads 5 afterwards, the evaluation really has expired: the VM then shuts down about hourly, and you need a newer ISO |

Check a guest by hand with `cscript slmgr.vbs /dlv` (the `/xpr` option shows the expiry
date). The build's final validation and `verify` both read the license of every VM.

Windows 11 Setup in a lab VM shows the build only after install, so a newer **build
number is not by itself proof** of a good evaluation; the activation result is.

### Golden images and Windows 11

A golden-image work VM is offline by design, so it can never activate. The `client`
(Windows 11) image therefore cannot be validated that way: `golden build client` reads the
unactivated state as 5 and refuses to capture it. Until that is solved (for example by an
online activation check), build the workstation from the ISO, as a normal `build` does. The
shipped config does exactly that: `golden_images.images` lists only the two Server images, so the
workstation installs from the ISO while the router and domain controller use golden images.
