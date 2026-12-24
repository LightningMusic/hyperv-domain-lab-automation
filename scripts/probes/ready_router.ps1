# `start` readiness: the router is ready when Routing and Remote Access (the NAT) is running. Prints ready=True|False and detail=...
# Runs on: guest router (read-only)

$s = (Get-Service RemoteAccess -ErrorAction SilentlyContinue).Status
"ready=" + [bool]($s -eq 'Running')
"detail=RemoteAccess is $s"
