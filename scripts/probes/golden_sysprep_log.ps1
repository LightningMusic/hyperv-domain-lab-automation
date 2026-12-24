# Print the end of Sysprep's logs and whether Sysprep is still running, to explain a Sysprep that did not shut the VM down.
# Runs on: guest (read-only)

foreach ($log in 'C:\Windows\System32\Sysprep\Panther\setuperr.log', 'C:\Windows\System32\Sysprep\Panther\setupact.log') {
    if (Test-Path -LiteralPath $log) { "--- $log"; Get-Content -LiteralPath $log -Tail 15 }
}
"sysprep process running: " + [bool](Get-Process -Name sysprep -ErrorAction SilentlyContinue)
