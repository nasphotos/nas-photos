// Shows the pictures from Windows to someone on Windows. Everyone else starts with the Mac's.
if (/^win/i.test(navigator.userAgentData?.platform || navigator.platform)) document.getElementById("windows").checked = true;
