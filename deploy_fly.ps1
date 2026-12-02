<# 
.SYNOPSIS
    Deploy trading bot to Fly.io free tier
.DESCRIPTION
    Run this script after preparing secrets. Requires flyctl installed and authenticated.
#>

# ============================================
# FLY.IO FREE TIER DEPLOYMENT SCRIPT
# ============================================

Write-Host "============================================" -ForegroundColor Cyan
Write-Host "Fly.io Free Tier Deployment - Trading Bot" -ForegroundColor Cyan
Write-Host "============================================" -ForegroundColor Cyan

# Check flyctl is installed
if (-not (Get-Command fly -ErrorAction SilentlyContinue)) {
    Write-Error "flyctl not found. Install: iwr https://fly.io/install.ps1 -useb | iex"
    exit 1
}

Write-Host "flyctl version: $(fly version)" -ForegroundColor Green

# Check authenticated
$auth = fly auth whoami 2>$null
if (-not $auth) {
    Write-Error "Not authenticated. Run: fly auth login"
    exit 1
}
Write-Host "Authenticated as: $auth" -ForegroundColor Green

# ============================================
# STEP 1: Create app (interactive - run once)
# ============================================
Write-Host "`n=== STEP 1: Create Fly App (run once) ===" -ForegroundColor Yellow
Write-Host "Run this command manually (interactive):" -ForegroundColor White
Write-Host "  fly launch --dockerfile Dockerfile --no-deploy" -ForegroundColor Cyan
Write-Host "  - App name: yourname-trading-bot (must be unique)" -ForegroundColor Gray
Write-Host "  - Region: iad (Virginia - closest to Alpaca NYC)" -ForegroundColor Gray
Write-Host "  - Postgres: No" -ForegroundColor Gray
Write-Host "  - Redis: No" -ForegroundColor Gray
Write-Host "  - Deploy now: No" -ForegroundColor Gray

$confirm = Read-Host "`nPress Enter after running 'fly launch' and creating fly.toml"
if (-not (Test-Path "fly.toml")) {
    Write-Error "fly.toml not found. Run 'fly launch' first."
    exit 1
}

# ============================================
# STEP 2: Create volume (run once)
# ============================================
Write-Host "`n=== STEP 2: Create Persistent Volume (run once) ===" -ForegroundColor Yellow
Write-Host "Running: fly volumes create bot_data --size 1 --region iad" -ForegroundColor Cyan
fly volumes create bot_data --size 1 --region iad

# ============================================
# STEP 3: Set secrets (YOU MUST EDIT THESE VALUES)
# ============================================
Write-Host "`n=== STEP 3: Set Secrets (EDIT VALUES BELOW) ===" -ForegroundColor Yellow
Write-Warning "YOU MUST REPLACE 'xxx' WITH YOUR ACTUAL KEYS BEFORE RUNNING!"

# Define secrets with placeholders - USER MUST EDIT THESE
$secrets = @{
    ALPACA_PAPER_KEY       = "xxx"  # REPLACE
    ALPACA_PAPER_SECRET    = "xxx"  # REPLACE
    FINNHUB_API_KEY        = "xxx"  # REPLACE
    TELEGRAM_BOT_TOKEN     = "xxx"  # REPLACE
    TELEGRAM_CHAT_ID       = "xxx"  # REPLACE
    GROQ_API_KEY           = "xxx"  # REPLACE (or use NVIDIA_API_KEY)
    HEARTBEAT_URL          = "https://hc-ping.com/your-uuid"  # REPLACE with your healthchecks.io URL
}

Write-Host "`nThe following secrets will be set (EDIT THE VALUES IN THIS SCRIPT FIRST):" -ForegroundColor Yellow
foreach ($key in $secrets.Keys) {
    Write-Host "  $key = $($secrets[$key])" -ForegroundColor Gray
}

$runSecrets = Read-Host "`nHave you edited the secret values in this script? (y/n)"
if ($runSecrets -ne 'y') {
    Write-Host "Aborted. Edit the secret values in deploy_fly.ps1 first." -ForegroundColor Red
    exit 1
}

Write-Host "`nSetting secrets..." -ForegroundColor Cyan
foreach ($key in $secrets.Keys) {
    $value = $secrets[$key]
    if ($value -eq "xxx" -or $value -eq "https://hc-ping.com/your-uuid") {
        Write-Warning "Skipping $key - still has placeholder value"
        continue
    }
    Write-Host "  Setting $key..." -ForegroundColor Cyan
    fly secrets set @{$key = $value}
}

# ============================================
# STEP 4: Deploy
# ============================================
Write-Host "`n=== STEP 4: Deploy ===" -ForegroundColor Yellow
Write-Host "Running: fly deploy" -ForegroundColor Cyan
fly deploy

# ============================================
# STEP 5: Watch logs
# ============================================
Write-Host "`n=== STEP 5: Watch Logs ===" -ForegroundColor Yellow
Write-Host "Running: fly logs -f (Ctrl+C to exit)" -ForegroundColor Cyan
fly logs -f