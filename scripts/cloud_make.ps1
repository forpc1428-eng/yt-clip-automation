param(
    [int]$Clips = 30,
    [string]$Video = "",
    [int]$PostsPerDay = 3,
    [switch]$DryRun
)

$repo = "forpc1428-eng/yt-clip-automation"
$wf = "auto_clip_and_schedule.yml"

$ghArgs = @(
    "workflow", "run", $wf,
    "--repo", $repo,
    "-f", "mode=cloud-batch",
    "-f", "num_clips=$Clips",
    "-f", "min_sec=30",
    "-f", "max_sec=58",
    "-f", "drive_upload=true",
    "-f", "yt_schedule=true",
    "-f", "captions=true",
    "-f", "hook_overlay=true",
    "-f", "posts_per_day=$PostsPerDay"
)
if ($Video.Trim()) {
    $ghArgs += @("-f", "video_url=$($Video.Trim())")
}

if ($DryRun) {
    Write-Output ("DRY_RUN: gh " + ($ghArgs -join " "))
    exit 0
}

& gh @ghArgs
if ($LASTEXITCODE -eq 0) {
    Write-Host ""
    Write-Host "Cloud job started for $Clips Shorts! You can close your laptop now." -ForegroundColor Green
    Write-Host "Watch live: https://github.com/$repo/actions" -ForegroundColor Cyan
}
