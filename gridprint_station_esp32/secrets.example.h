// Copy this file to secrets.h (same folder) and fill in your values.
// secrets.h is in .gitignore so your Wi-Fi password and token never go to GitHub.
// Easiest: copy secrets.h from a working station and change STATION_ID only.
const char* WIFI_SSID  = "YOUR_WIFI_NAME";
const char* WIFI_PASS  = "YOUR_WIFI_PASSWORD";
const char* SERVER_URL = "https://ibrahimsadat123.pythonanywhere.com/gridprint/ingest";
const char* STATION_ID = "lhr-01";   // letters, digits, - or _ ; must be different for every station (can be changed later over Bluetooth)
const char* TOKEN      = "SAME_TOKEN_AS_STATION_ISB_01";
const char* BLE_PIN    = "0000";   // setup PIN: the setup hotspot password is "gridprint" + this (e.g. gridprint4821); pick your own
