# install_media

Drop the evaluation ISOs here. Everything in this folder except this file is
gitignored; ISOs are never committed.

Expected files:

| File                                   | Used for                                          |
|----------------------------------------|---------------------------------------------------|
| `SERVER2022_EVAL_x64FRE_en-us.iso`     | Router, domain controller, storage server         |
| `Windows_11_Eval.iso`                  | Workstation                                       |

The Microsoft evaluation ISOs come from the Microsoft Evaluation Center.

## Evaluation ISOs go stale

Evaluation builds carry a license period. A Windows 11 Enterprise Evaluation image
that is old enough comes up **already expired** ("Notification mode"), and Windows then
powers the VM off about an hour after every boot. The Server 2022 evaluation is fine
(180 days from install). The build's final validation checks every VM's license and
prints a warning like

    AcmeWks1001: Windows license is NOT in good standing ...

If you see it, download a **current** Windows 11 Enterprise Evaluation ISO from the
Evaluation Center, save it here as `Windows_11_Eval.iso`, and rebuild the workstation.
You can check an install by hand in the guest with `cscript slmgr.vbs /xpr`.
