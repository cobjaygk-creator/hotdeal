# WSL IP가 바뀌어도 portproxy를 자동 갱신
$wslIp = (wsl hostname -I).Trim().Split()[0]
netsh interface portproxy delete v4tov4 listenport=28431 listenaddress=0.0.0.0 2>$null
netsh interface portproxy add v4tov4 listenport=28431 listenaddress=0.0.0.0 connectport=28431 connectaddress=$wslIp
Restart-Service iphlpsvc -Force
Write-Host "Proxy portproxy updated: $wslIp`:28431"
