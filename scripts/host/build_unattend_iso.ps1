# Pack a staging folder into an ISO (ISO9660 + Joliet) with IMAPI2 so Setup finds autounattend.xml at the root.
# Runs on: the Hyper-V host
# Placeholders: STAGE_DIR, ISO_PATH

Add-Type -TypeDefinition @"
using System;
using System.IO;
using System.Runtime.InteropServices.ComTypes;
public static class AcmeIso {
    public static void Write(object stream, string path, int blockSize, int totalBlocks) {
        IStream s = (IStream)stream;
        byte[] buf = new byte[blockSize];
        using (FileStream fs = File.Create(path)) {
            for (int i = 0; i < totalBlocks; i++) {
                s.Read(buf, blockSize, IntPtr.Zero);
                fs.Write(buf, 0, blockSize);
            }
        }
    }
}
"@
$fsi = New-Object -ComObject IMAPI2FS.MsftFileSystemImage
$fsi.VolumeName = "UNATTEND"
$fsi.FileSystemsToCreate = 3          # ISO9660 + Joliet
$fsi.Root.AddTree("__STAGE_DIR__", $false)
$img = $fsi.CreateResultImage()
[AcmeIso]::Write($img.ImageStream, "__ISO_PATH__", $img.BlockSize, $img.TotalBlocks)
Write-Output "Unattend ISO built: __ISO_PATH__"
