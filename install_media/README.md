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

### Telling a good ISO from an expired one

A newer **build number is not proof of a valid evaluation.** An image labelled
"Enterprise Evaluation" can be a recent build whose evaluation window is already over
(its license is the `TIMEBASED_EVAL` channel with an end date that has passed): it
installs fine and reports status 5, "grace period expired", at its very first boot.
The only reliable test is to install it, and the golden-image build does exactly that
first: `python main.py golden build client` installs Windows 11 in an offline VM and
**refuses to capture it** if the license is not usable, so you find out in about 25
minutes instead of after a full lab build. License status is read from
`SoftwareLicensingProduct.LicenseStatus`:

| Status | Meaning | Verdict |
|---|---|---|
| 1 | licensed (activated evaluation) | good |
| 2 | out-of-box grace, days left | good: a fresh evaluation that has not reached the internet yet (golden-image work VMs are offline, so this is their normal state) |
| 5 | notification mode / grace expired | **expired**: the VM shuts down about hourly. Use a different ISO |
