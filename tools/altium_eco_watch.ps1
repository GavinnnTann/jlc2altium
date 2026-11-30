# Waits for Altium's Engineering Change Order dialog, presses "Execute Changes", then "Close".
# `altium-pcb eco <board.PcbDoc>` starts it, then runs Import Changes (WorkspaceManager:Compare, ObjectKind=Project,
# Action=UpdateMe) through altium-mcp's run_altium_script with the board focused. The ECO dialog is a form that the
# script sandbox cannot close, so this presses its buttons through UI Automation. It executes every change listed.
# Logs what it sees to altium_eco_watch.log in %TEMP% (UTF-8). Touches only windows of X2.EXE.
param([int]$TimeoutSec = 150)
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$log = Join-Path $env:TEMP "altium_eco_watch.log"
"start $(Get-Date -Format o)" | Out-File $log -Encoding utf8
$AE = [System.Windows.Automation.AutomationElement]
$TS = [System.Windows.Automation.TreeScope]
$x2 = (Get-Process X2 -ErrorAction SilentlyContinue | Select-Object -First 1).Id
"x2 pid $x2" | Out-File $log -Append -Encoding utf8
$deadline = (Get-Date).AddSeconds($TimeoutSec)
function Find-Button($win, $name) {
    $c = New-Object System.Windows.Automation.PropertyCondition($AE::NameProperty, $name)
    return $win.FindFirst($TS::Descendants, $c)
}
function Press($el) {
    try {
        $p = $el.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern)
        $p.Invoke(); return $true
    } catch { "invoke failed: $_" | Out-File $log -Append -Encoding utf8; return $false }
}
$done = $false
while ((Get-Date) -lt $deadline -and -not $done) {
    $pc = New-Object System.Windows.Automation.PropertyCondition($AE::ProcessIdProperty, $x2)
    $wins = $AE::RootElement.FindAll($TS::Children, $pc)
    foreach ($w in $wins) {
        $title = $w.Current.Name
        if ($title -like "*Engineering Change Order*") {
            "found: $title" | Out-File $log -Append -Encoding utf8
            Start-Sleep -Milliseconds 800
            $exec = Find-Button $w "Execute Changes"
            if (-not $exec) {
                "no Execute Changes button; children:" | Out-File $log -Append -Encoding utf8
                $all = $w.FindAll($TS::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
                foreach ($e in $all) { "  [$($e.Current.ControlType.ProgrammaticName)] '$($e.Current.Name)' class=$($e.Current.ClassName)" | Out-File $log -Append -Encoding utf8 }
                $done = $true; break
            }
            if (Press $exec) { "pressed Execute Changes" | Out-File $log -Append -Encoding utf8 }
            # wait until the execution finishes (Close becomes enabled again), then close
            Start-Sleep -Seconds 6
            for ($i = 0; $i -lt 60; $i++) {
                $close = Find-Button $w "Close"
                if ($close -and $close.Current.IsEnabled) { break }
                Start-Sleep -Milliseconds 500
            }
            # report the status column briefly
            $texts = $w.FindAll($TS::Descendants, [System.Windows.Automation.Condition]::TrueCondition) | Where-Object { $_.Current.Name -match "Done|Error|Failed|Unknown" } | Select-Object -First 5
            foreach ($t in $texts) { "  status: '$($t.Current.Name)'" | Out-File $log -Append -Encoding utf8 }
            if ($close -and (Press $close)) { "pressed Close" | Out-File $log -Append -Encoding utf8 }
            $done = $true; break
        }
    }
    Start-Sleep -Milliseconds 500
}
"end done=$done $(Get-Date -Format o)" | Out-File $log -Append -Encoding utf8
