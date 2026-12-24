# Report on one virtual disk file: type (Dynamic/Differencing), size, space used and parent.  Emits an object; the caller turns it into JSON.
# Runs on: the Hyper-V host (read-only)
# Placeholders: PATH

$v = Get-VHD -Path "__PATH__" -ErrorAction Stop
[pscustomobject]@{
    Type   = "$($v.VhdType)"
    SizeGB = [math]::Round($v.Size / 1GB)
    UsedGB = [math]::Round($v.FileSize / 1GB, 2)
    Parent = "$($v.ParentPath)"
}
