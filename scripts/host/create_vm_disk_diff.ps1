# A differencing system disk on top of a golden image: the parent is never written to, so this VM starts in seconds and costs only what it changes.
# Runs on: the Hyper-V host (inserted into create_vm)
# Placeholders: PARENT

New-VHD -Path $vhdPath -ParentPath "__PARENT__" -Differencing | Out-Null
