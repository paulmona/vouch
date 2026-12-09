/// What this build of the app can show (`Supports` in the contract). Sent
/// in full at pairing and with every check-in; the server sends no request
/// kind or push kind missing from it.
const appSupports = <String>['api_call', 'grant_change', 'notice'];
