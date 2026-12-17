param([Parameter(Mandatory=$true)][string]$Title)
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$form=New-Object System.Windows.Forms.Form
$form.Text=$Title
$form.Size=New-Object System.Drawing.Size(520,360)
$form.StartPosition='CenterScreen'
$inputBox=New-Object System.Windows.Forms.TextBox
$inputBox.Name='AIInput'
$inputBox.Location=New-Object System.Drawing.Point(24,24)
$inputBox.Size=New-Object System.Drawing.Size(360,28)
$apply=New-Object System.Windows.Forms.Button
$apply.Text='Apply test'
$apply.Location=New-Object System.Drawing.Point(24,64)
$apply.Size=New-Object System.Drawing.Size(150,36)
$status=New-Object System.Windows.Forms.Label
$status.Text='READY'
$status.Location=New-Object System.Drawing.Point(24,110)
$status.AutoSize=$true
$apply.Add_Click({$status.Text='APPLIED: '+$inputBox.Text})
$surface=New-Object System.Windows.Forms.Panel
$surface.Name='MouseSurface'
$surface.Location=New-Object System.Drawing.Point(24,150)
$surface.Size=New-Object System.Drawing.Size(380,100)
$surface.BackColor=[System.Drawing.Color]::LightBlue
$surface.TabStop=$true
$mouseStatus=New-Object System.Windows.Forms.Label
$mouseStatus.Text='MOUSE READY'
$mouseStatus.Location=New-Object System.Drawing.Point(24,265)
$mouseStatus.AutoSize=$true
$script:downX=0
$script:downY=0
$surface.Add_MouseDown({param($sender,$e);$script:downX=$e.X;$script:downY=$e.Y;$surface.Focus()|Out-Null})
$surface.Add_MouseUp({param($sender,$e);if(([math]::Abs($e.X-$script:downX)+[math]::Abs($e.Y-$script:downY)) -gt 12){$mouseStatus.Text='DRAG PASSED'}else{$mouseStatus.Text='CLICK PASSED'}})
$surface.Add_MouseWheel({param($sender,$e);if($e.Delta -ne 0){$mouseStatus.Text='SCROLL PASSED'}})
$form.Controls.AddRange(@($inputBox,$apply,$status,$surface,$mouseStatus))
[void]$form.ShowDialog()
