# 把整個 app 資料夾搬到另一個磁碟（預設 E 槽）—— C 槽快滿的時候用
#
#   最簡單的用法：先關掉 app、ComfyUI、WanGP 的黑色視窗，再雙擊 move-to-drive.bat
#   搬到別的磁碟：move-to-drive.bat -Drive D
#   指定資料夾：  move-to-drive.bat -Target "E:\AI\wan-video"（有 -Target 時 -Drive 不用給）
#
# 搬的是這個資料夾裡的全部東西：程式、ComfyUI（所有模型都在它裡面）、
# Python 環境（venv）、成品（data\）、金鑰（.env）、WanGP 和它下載的模型。
#
# 做法很保守，順序固定：
#   1. 先完整「複製」到新位置（robocopy；中途關掉也沒關係，重跑會接著複製）
#   2. 逐一核對：每個檔案都要在新位置找得到、大小一模一樣
#   3. 你按 Y 確認之後，才刪掉舊的
#   4. 在舊位置留一個「目錄連結（junction）」指到新位置。它不佔空間，
#      舊的捷徑、WanGP 記住的環境路徑、任何寫死舊路徑的東西都照樣能用。
# update-and-start.bat 記住的資料夾位置也會改成新位置。
# 最後會問你要不要順便清掉 pip、uv 的下載快取，以及把 Hugging Face 快取也搬過去。
#
# 這個檔案必須存成「UTF-8 with BOM + CRLF」，理由見 setup-windows.ps1 的說明。
param(
  [string]$Drive = 'E',
  [string]$Target = '',
  [switch]$Yes
)

$ErrorActionPreference = 'Stop'

function Say($m) { Write-Host ''; Write-Host "=== $m ===" -ForegroundColor Cyan }
function Ok($m) { Write-Host "  OK  $m" -ForegroundColor Green }
function Warn($m) { Write-Host "  !!  $m" -ForegroundColor Yellow }
function Die($lines) {
  Write-Host ''
  Write-Host '失敗：' -ForegroundColor Red
  foreach ($line in @($lines)) { Write-Host "  $line" -ForegroundColor Red }
  exit 1
}
function Gb([double]$bytes) { return ('{0:N1} GB' -f ($bytes / 1GB)) }
function Ask($question) {
  if ($Yes) { return $true }
  $answer = Read-Host "  $question（輸入 Y 確定，直接按 Enter 取消）"
  return ($answer -match '^\s*[Yy]')
}
# On an optional step (the Hugging Face cache) a problem is only a warning: the
# app itself has moved by then, and the script should still finish normally.
function Fail($optional, $lines) {
  if (-not $optional) { Die $lines }
  foreach ($line in @($lines)) { Warn $line }
}
function Test-Link([string]$path) {
  $item = Get-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
  return [bool]($item -and (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0))
}

# \\?\ paths get past the 260-character limit, but only where .NET accepts
# them - checked once here rather than failing on the first long path.
$LongPrefix = ''
try {
  if ((New-Object System.IO.DirectoryInfo ('\\?\' + $env:SystemRoot)).Exists) { $LongPrefix = '\\?\' }
} catch { }

# Every file under a folder with its size and last-write time, keyed by
# relative path, plus every link (junction / symbolic link) met on the way.
# .NET directly rather than Get-ChildItem: Windows PowerShell 5.1 follows
# junctions while recursing.
function Get-Inventory([string]$root) {
  $files = @{}
  $links = New-Object 'System.Collections.Generic.List[string]'
  $prefix = $LongPrefix + $root
  $stack = New-Object 'System.Collections.Generic.Stack[System.IO.DirectoryInfo]'
  $stack.Push((New-Object System.IO.DirectoryInfo $prefix))
  $bytes = 0.0
  while ($stack.Count -gt 0) {
    $dir = $stack.Pop()
    foreach ($item in $dir.GetFileSystemInfos()) {
      $rel = $item.FullName.Substring($prefix.Length).TrimStart('\')
      if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
        $links.Add($rel)
        continue
      }
      if ($item -is [System.IO.DirectoryInfo]) {
        $stack.Push($item)
      } else {
        $files[$rel] = [long[]]@($item.Length, $item.LastWriteTimeUtc.Ticks)
        $bytes += $item.Length
      }
    }
  }
  return [pscustomobject]@{ Files = $files; Links = $links; Bytes = $bytes }
}

# A native command whose stderr must not become a terminating error: Windows
# PowerShell 5.1 turns a redirected stderr line into one under 'Stop' (see the
# note in update-windows.ps1), even when the command itself succeeded.
function Invoke-Quiet([string]$exe, [string[]]$arguments) {
  $old = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  try { $out = & $exe @arguments 2>$null } finally { $ErrorActionPreference = $old }
  return [pscustomobject]@{ Code = $LASTEXITCODE; Text = ((@($out) -join "`n").Trim()) }
}

# Empties a folder and removes it. robocopy /MIR from an empty folder rather
# than Remove-Item -Recurse, because it copes with paths over 260 characters.
# Only ever called on a tree already checked to contain no links.
function Remove-Tree([string]$path) {
  $empty = Join-Path $env:TEMP ('anim-empty-' + [guid]::NewGuid().ToString('N'))
  New-Item -ItemType Directory -Path $empty | Out-Null
  # Git for Windows keeps its object files read-only; clear that first.
  $null = Invoke-Quiet 'attrib.exe' @('-R', (Join-Path $path '*'), '/S', '/D')
  $null = Invoke-Quiet 'robocopy.exe' @($empty, $path, '/MIR', '/R:1', '/W:1', '/NFL', '/NDL', '/NJH', '/NJS', '/NP')
  [IO.Directory]::Delete($empty)
  [IO.Directory]::Delete($path)
}

# update-and-start.bat (which can live on the Desktop) remembers in this file
# where the app is. Written the way the launcher writes it: UTF-8, no BOM, no
# line break.
function Save-Memo([string]$path) {
  $memo = 'wan-video-launcher.txt'
  try {
    $memo = Join-Path $env:LOCALAPPDATA 'wan-video-launcher.txt'
    [IO.File]::WriteAllText($memo, $path, (New-Object System.Text.UTF8Encoding $false))
    Ok "update-and-start.bat 以後會開 $path"
  } catch {
    Warn "沒辦法更新 $memo（$($_.Exception.Message)）。update-and-start.bat 找不到資料夾時，把新位置拖進它的視窗就好。"
  }
}

# Copy, check every file, then (after the caller's go-ahead) delete the original
# and leave a junction behind. Returns the number of bytes freed.
function Move-Tree([string]$from, [string]$to, [string]$what, [scriptblock]$confirm, [switch]$Optional) {
  Write-Host "  正在清點 $what 的檔案（檔案很多時要一兩分鐘）..."
  $before = Get-Inventory $from
  if ($before.Links.Count) {
    $shown = @($before.Links | Select-Object -First 10 | ForEach-Object { "      $_" })
    Fail $Optional (@("$from 裡面有連結（junction 或符號連結）。自動搬可能誤刪連結另一端的東西，所以先停下來：") +
                    $shown + @('把這些連結移走或改成真的資料夾，再執行一次。什麼都還沒動。'))
    return 0.0
  }
  Ok ('{0:N0} 個檔案，共 {1}' -f $before.Files.Count, (Gb $before.Bytes))

  # A copy that was completed and checked before, then kept instead of
  # replacing this one, may have been used since. Its newer files must survive.
  $marker = Join-Path $to '.move-to-drive-checked'
  $checked = $false
  $existing = 0.0
  if (Test-Path -LiteralPath $to) {
    if ((Test-Link $to) -or -not (Test-Path -LiteralPath $to -PathType Container)) {
      Fail $Optional @("$to 已經存在，但不是一般的資料夾（是檔案或連結）。換個目的地再執行一次。什麼都還沒動。")
      return 0.0
    }
    $checked = Test-Path -LiteralPath $marker
    $existing = (Get-Inventory $to).Bytes
    if ($existing -gt 0) {
      if ($checked) {
        Warn "$to 之前已經完整複製、核對過一次（$(Gb $existing)）。"
        Warn '會補上兩邊的差異；在那邊用過之後比較新的檔案會保留，不會被這邊舊的蓋掉。'
      } else {
        Warn "$to 已經存在，裡面有 $(Gb $existing)（之前搬到一半？）。"
        Warn '會把這邊的檔案補進去：缺的補上，不一樣的換成這邊的版本。'
      }
      if (-not (Ask '確定要補進這個資料夾嗎？')) {
        Fail $Optional @('已取消，什麼都還沒動。', '要搬到別的資料夾：move-to-drive.bat -Target "E:\另一個資料夾"')
        return 0.0
      }
    }
  }
  $letter = $to.Substring(0, 1)
  $free = (Get-PSDrive -Name $letter).Free
  $need = [math]::Max(0.0, $before.Bytes - $existing) + 2GB
  if ($free -lt $need) {
    Fail $Optional @("${letter}: 只剩 $(Gb $free)，搬 $what 需要 $(Gb $need)（含 2GB 緩衝）。", '先清出空間再來，什麼都還沒動。')
    return 0.0
  }
  Ok "${letter}: 剩 $(Gb $free)，夠用"

  Write-Host "  開始複製到 $to。大檔案（模型）一個要好幾分鐘，畫面停住是正常的；"
  Write-Host '  中途關掉也沒關係，重跑會接著複製。'
  $log = Join-Path $env:TEMP 'anim-move.log'
  $flags = @('/E', '/COPY:DAT', '/DCOPY:T', '/XJ', '/FFT', '/R:2', '/W:3', '/MT:8', '/NP', '/NDL', '/NJH', "/LOG+:$log", '/TEE')
  # /XO keeps files that are newer on the other side - only after a checked
  # copy, because a half-copied file from an interrupted run must be redone.
  if ($checked) { $flags = @('/XO') + $flags }
  # Out-Host: inside a function, uncaptured output would become part of the
  # return value instead of reaching the screen.
  & robocopy.exe $from $to @flags | Out-Host
  $code = $LASTEXITCODE
  if ($code -ge 8) {
    Fail $Optional @("複製沒有完成（robocopy 結束代碼 $code），詳細紀錄在 $log。",
                     "原本的 $from 完全沒動。修好之後再執行一次，會接著複製。")
    return 0.0
  }

  Write-Host '  核對中...'
  $after = Get-Inventory $to
  $bad = New-Object 'System.Collections.Generic.List[string]'
  $kept = 0
  $slack = [TimeSpan]::FromSeconds(2).Ticks
  foreach ($rel in $before.Files.Keys) {
    $was = $before.Files[$rel]
    $now = $after.Files[$rel]
    if ($null -ne $now -and $now[0] -eq $was[0]) { continue }
    if ($null -ne $now -and $checked -and ($now[1] - $was[1]) -gt $slack) { $kept++; continue }
    $bad.Add($rel)
  }
  if ($bad.Count) {
    $shown = @($bad | Select-Object -First 10 | ForEach-Object { "      $_" })
    Fail $Optional (@("新位置有 $($bad.Count) 個檔案不見或大小不對，例如：") + $shown +
                    @("原本的 $from 完全沒動。再執行一次通常就好（會補齊）。"))
    return 0.0
  }
  Ok ('{0:N0} 個檔案全部對上，大小一模一樣' -f ($before.Files.Count - $kept))
  if ($kept) { Ok "另外 $kept 個檔案在新位置上比較新（在那邊用過了），保留新位置的版本" }
  try { [IO.File]::WriteAllText($marker, $from) } catch { }

  if (-not (& $confirm)) { return 0.0 }

  try {
    Remove-Tree $from
  } catch {
    Warn "舊的 $from 沒刪乾淨（$($_.Exception.Message)）。"
    Warn "資料已經完整在 $to 了。關掉開著那個資料夾的視窗（或重開機）之後，手動把 $from 剩下的東西刪掉就好。"
    return 0.0
  }
  Ok "已刪掉舊的 $from"
  Remove-Item -LiteralPath $marker -Force -ErrorAction SilentlyContinue
  try {
    New-Item -ItemType Junction -Path $from -Target $to | Out-Null
    Ok "$from 現在是指到 $to 的連結，不佔空間，舊路徑照樣能用"
  } catch {
    Warn "留連結失敗（$($_.Exception.Message)）。資料都在 $to，只是舊路徑不能用了。"
  }
  return $before.Bytes
}

$phase = 'check'
try {
  # This window must not be holding the folder it is about to delete.
  [Environment]::CurrentDirectory = $env:TEMP
  Set-Location -LiteralPath $env:TEMP

  Say '檢查'
  if (Test-Link $PSScriptRoot) {
    $real = (@((Get-Item -LiteralPath $PSScriptRoot -Force).Target) -join ', ')
    Die @("這個資料夾已經搬過了：$PSScriptRoot 現在只是一個連結（指到 $real）。",
          "要用的話直接開 $real 裡的 start.bat。")
  }
  $src = (Get-Item -LiteralPath $PSScriptRoot -Force).FullName.TrimEnd('\')
  if ($src.Length -le 3 -or -not ((Test-Path -LiteralPath (Join-Path $src 'start.bat')) -and
                                   (Test-Path -LiteralPath (Join-Path $src 'app\server.py')))) {
    Die @("$src 看起來不是這個 app 的資料夾（找不到 start.bat 或 app\server.py）。",
          '請把 move-to-drive.bat 留在 app 資料夾裡執行。')
  }
  $letter = $Drive -replace '[\s:\\]', ''
  if ($letter -notmatch '^[A-Za-z]$') { Die "看不懂磁碟代號「$Drive」（例如 E）。" }
  if (-not $Target) { $Target = '{0}:\{1}' -f $letter.ToUpper(), (Split-Path -Leaf $src) }
  $dst = [IO.Path]::GetFullPath($Target).TrimEnd('\')
  if ($dst -notmatch '^[A-Za-z]:\\.') {
    Die "目的地要是這台電腦某個磁碟上的資料夾（例如 E:\wan-video），「$Target」不行。"
  }
  $dstRoot = [IO.Path]::GetPathRoot($dst)
  if (-not (Test-Path -LiteralPath $dstRoot)) { Die "找不到 $dstRoot —— 這台電腦有這個磁碟嗎？" }
  if ([IO.Path]::GetPathRoot($src) -eq $dstRoot) {
    Die @("$src 已經在 $dstRoot 上了，不用搬。",
          '（舊磁碟上如果還留著另一份，要處理那一份，請執行那一份裡面的 move-to-drive.bat。）')
  }
  $fs = ''
  try { $fs = (Get-Volume -DriveLetter $dstRoot.Substring(0, 1) -ErrorAction Stop).FileSystem } catch { }
  if ($fs -eq 'FAT32') {
    Die "$dstRoot 是 FAT32 格式，放不下超過 4GB 的檔案（模型多半比這大）。請換一個 NTFS 或 exFAT 的磁碟。"
  }
  # A junction can only point at a local disk.
  $type = ''
  try { $type = (New-Object System.IO.DriveInfo $dstRoot).DriveType.ToString() } catch { }
  if ($type -eq 'Network' -or $type -eq 'CDRom') {
    Die "$dstRoot 是網路磁碟或光碟機，舊位置沒辦法留連結指過去。請換一個這台電腦上的硬碟。"
  }
  if ($type -eq 'Removable') {
    Warn "$dstRoot 是可移除的磁碟（例如隨身碟）。拔掉的時候 app 就打不開，讀模型也會比較慢。"
    if (-not (Ask '還是要搬到這裡嗎？')) { Die '已取消，什麼都還沒動。' }
  }
  if ($env:OneDrive -and $src.StartsWith($env:OneDrive, [StringComparison]::OrdinalIgnoreCase)) {
    Warn '這個資料夾在 OneDrive 底下。同步中的檔案會被鎖住，只在雲端的檔案也要先下載回來。'
    Warn '建議先暫停 OneDrive 同步再繼續。'
    if (-not (Ask '還是要繼續嗎？')) { Die '已取消，什麼都還沒動。' }
  }
  Ok "從 $src"
  Ok "搬到 $dst"

  $phase = 'stop'
  Say '確認沒有程式正在用這個資料夾'
  $procs = @()
  try {
    $procs = @(Get-CimInstance Win32_Process)
  } catch {
    Warn "沒辦法列出執行中的程式（$($_.Exception.Message)）。"
    if (-not (Ask 'app、ComfyUI、WanGP 的黑色視窗都已經關掉了嗎？')) { Die '請先關掉那些視窗，再執行一次。什麼都還沒動。' }
  }
  $parentId = 0
  foreach ($p in $procs) { if ([int]$p.ProcessId -eq $PID) { $parentId = [int]$p.ParentProcessId } }
  # This PowerShell and the cmd.exe running move-to-drive.bat mention the folder too.
  $mine = @($PID, $parentId)
  $pattern = [regex]::Escape($src) + '(\\|"|\s|$)'
  $busy = @{}
  foreach ($p in $procs) {
    $id = [int]$p.ProcessId
    if ($mine -contains $id) { continue }
    if (($p.ExecutablePath -and $p.ExecutablePath.StartsWith($src + '\', [StringComparison]::OrdinalIgnoreCase)) -or
        ($p.CommandLine -and $p.CommandLine -match $pattern)) { $busy[$id] = $p }
  }
  # Their child processes as well: a venv's python.exe starts the real
  # interpreter as a child whose command line need not mention this folder.
  do {
    $grew = $false
    foreach ($p in $procs) {
      $id = [int]$p.ProcessId
      $parent = $busy[[int]$p.ParentProcessId]
      if ($parent -and -not $busy.ContainsKey($id) -and $mine -notcontains $id -and
          $parent.CreationDate -le $p.CreationDate) {
        $busy[$id] = $p
        $grew = $true
      }
    }
  } while ($grew)
  if ($busy.Count) {
    Warn '這些程式還開著（多半是 app、ComfyUI、WanGP 的黑色視窗）：'
    foreach ($p in $busy.Values) { Write-Host ('      {0}（PID {1}）' -f $p.Name, $p.ProcessId) }
    if (-not (Ask '要我把它們關掉嗎？')) { Die '請先關掉那些視窗，再執行一次。什麼都還沒動。' }
    foreach ($id in @($busy.Keys)) { try { Stop-Process -Id $id -Force -ErrorAction Stop } catch { } }
    Start-Sleep -Seconds 3
    Ok '已關閉'
  } elseif ($procs.Count) {
    Ok '沒有'
  }

  $phase = 'move'
  Say "搬 $src → $dst"
  $confirm = {
    Save-Memo $dst
    Write-Host ''
    Write-Host "  新的位置已經核對完成：$dst"
    Write-Host "  接下來會刪掉舊的 $src，再在那裡留一個指到新位置的連結。"
    if (Ask '要刪掉舊的嗎？') { return $true }
    Warn '沒有刪。現在兩邊各有一份，update-and-start.bat 已經改成開新位置那份。'
    Warn "確定新位置沒問題之後，再執行一次舊位置（$src）裡的 move-to-drive.bat："
    Warn '這次很快，它會補上兩邊的差異（新位置比較新的檔案會保留），再問你一次要不要刪。'
    return $false
  }
  $freed = Move-Tree $src $dst '這個 app' $confirm

  $phase = 'caches'
  Say '下載快取（可以不做）'
  # Optional extras: a failure here is a warning, the move itself is done.
  try {
    $vpy = Join-Path $dst 'venv\Scripts\python.exe'
    if (Test-Path -LiteralPath $vpy) {
      $pip = Invoke-Quiet $vpy @('-m', 'pip', 'cache', 'dir')
      $pipDir = (@($pip.Text -split "`n") | Select-Object -Last 1).Trim()
      if ($pip.Code -eq 0 -and $pipDir -and (Test-Path -LiteralPath $pipDir)) {
        $size = (Get-Inventory $pipDir).Bytes
        if ($size -gt 200MB) {
          if (Ask "pip 的下載快取在 $pipDir，$(Gb $size)。清掉嗎？（之後需要時會重新下載）") {
            $done = Invoke-Quiet $vpy @('-m', 'pip', 'cache', 'purge')
            if ($done.Code -eq 0) { Ok '已清掉 pip 快取'; $freed += $size } else { Warn 'pip 快取沒清乾淨，之後可以再試一次' }
          }
        } else {
          Ok 'pip 快取很小，不用管'
        }
      }
    }
    $uvCache = Join-Path $env:LOCALAPPDATA 'uv\cache'
    if ($env:UV_CACHE_DIR) { $uvCache = $env:UV_CACHE_DIR }
    if ((Test-Path -LiteralPath $uvCache) -and -not (Test-Link $uvCache)) {
      $uvInv = Get-Inventory $uvCache
      if ($uvInv.Bytes -gt 200MB -and (Ask "uv 的下載快取在 $uvCache，$(Gb $uvInv.Bytes)。清掉嗎？（只是下載快取）")) {
        $uvExe = @((Get-Command uv.exe -ErrorAction SilentlyContinue).Source,
                   (Join-Path $env:USERPROFILE '.local\bin\uv.exe'),
                   (Join-Path $dst 'WanGP\env_venv\Scripts\uv.exe'),
                   (Join-Path $dst 'venv\Scripts\uv.exe')) |
                 Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Select-Object -First 1
        if ($uvExe) {
          $done = Invoke-Quiet $uvExe @('cache', 'clean')
          if ($done.Code -eq 0) { Ok '已清掉 uv 快取'; $freed += $uvInv.Bytes } else { Warn "uv cache clean 沒有成功：$($done.Text)" }
        } elseif ($uvInv.Links.Count) {
          Warn '快取裡有連結，又找不到 uv.exe，為了安全不自動刪。之後可以用 uv cache clean 清。'
        } else {
          try { Remove-Tree $uvCache; Ok '已清掉 uv 快取'; $freed += $uvInv.Bytes } catch { Warn "uv 快取沒清乾淨：$($_.Exception.Message)" }
        }
      }
    }
    if (-not $env:HF_HOME -and -not $env:HF_HUB_CACHE) {
      $hf = Join-Path $env:USERPROFILE '.cache\huggingface'
      if ((Test-Path -LiteralPath $hf) -and -not (Test-Link $hf)) {
        $hfInv = Get-Inventory $hf
        if ($hfInv.Bytes -gt 1GB) {
          $newHf = '{0}:\cache\huggingface' -f $dst.Substring(0, 1)
          if ($hfInv.Links.Count) {
            Warn "Hugging Face 的下載快取（$hf，$(Gb $hfInv.Bytes)）裡面用了符號連結，自動搬不安全，略過。"
          } elseif (Ask "Hugging Face 的下載快取在 $hf，$(Gb $hfInv.Bytes)。搬到 $newHf 嗎？（舊位置會留連結，用到它的程式照樣能用）") {
            $freed += (Move-Tree $hf $newHf 'Hugging Face 快取' { return $true } -Optional)
          }
        }
      }
    }
  } catch {
    Warn "清快取時出錯：$($_.Exception.Message)。主要的搬家已經完成，這個錯誤不影響 app。"
  }

  $phase = 'done'
  Say '完成'
  if ($freed -gt 0) { Ok "大約空出了 $(Gb $freed)" }
  if (Test-Link $src) {
    Write-Host "  以後直接開 $dst 裡的 start.bat 或 update-and-start.bat。" -ForegroundColor Green
    Write-Host '  舊位置現在只是指到新位置的連結（不佔空間），桌面上的舊捷徑也照樣能用。' -ForegroundColor Green
  } elseif (Test-Path -LiteralPath $src) {
    Write-Host "  舊位置 $src 還在。以後請從 $dst 執行 start.bat。" -ForegroundColor Green
  } else {
    Write-Host "  以後請從 $dst 執行 start.bat；桌面上指到舊位置的捷徑要換成新位置的。" -ForegroundColor Green
  }
  exit 0
} catch {
  $why = $_.Exception.Message
  if ($phase -eq 'check' -or $phase -eq 'stop') { Die @("意外錯誤：$why", '什麼都還沒動。') }
  if ($phase -eq 'caches' -or $phase -eq 'done') { Die @("意外錯誤：$why", '搬家已經完成，這個錯誤不影響 app。') }
  Die @("意外錯誤：$why",
        '刪除舊資料夾一定在「全部核對完成、你按 Y」之後才做。',
        '修好之後再執行一次就好：已經複製的部分會接著做，不會重來。')
}
