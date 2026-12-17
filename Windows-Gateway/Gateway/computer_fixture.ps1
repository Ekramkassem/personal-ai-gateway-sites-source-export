param([string]$Title)
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$form=New-Object System.Windows.Forms.Form
$form.Text=$Title
$form.Size=New-Object System.Drawing.Size(360,220)
$form.StartPosition='CenterScreen'
$label=New-Object System.Windows.Forms.Label
$label.Text='READY'
$label.Location=New-Object System.Drawing.Point(24,22)
$label.AutoSize=$true
$button=New-Object System.Windows.Forms.Button
$button.Text='Test action'
$button.Location=New-Object System.Drawing.Point(24,70)
$button.Size=New-Object System.Drawing.Size(180,40)
$button.Add_Click({$label.Text='ACTION PASSED'})
$form.Controls.Add($label)
$form.Controls.Add($button)
[void]$form.ShowDialog()
