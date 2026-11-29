### Omnipod 5
- An Omnipod 5 pairing needs a controller key and certificate, which a phone downloads and the Simulator cannot. This
  build has a self-signed set compiled in that pairs with the emulator alone, so after Pod Type the app shows Omnipod 5
  Setup with "Ready to pair with an Omnipod 5 Pod." (Continue). If it offers to download a certificate instead, the
  data is missing from the build: say so in a note; the download cannot work here.
- An Omnipod 5 pod refuses any command that starts or stops insulin unless it is signed by the controller it paired
  with. `pod status --field signedRejected` counts the refusals: it should stay 0, and anything above zero is a
  finding (which command, from `pod log --grep sign`).
- The pairing exchange is longer than a DASH's (certificates and signatures both ways); `pod log` shows its rounds
  and "the phone's SPS2 signature verifies".
