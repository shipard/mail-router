# spravuje shpd-mail, přepíše upgrade; vlastní úpravy do /etc/rspamd/override.d/
# (shipard-mail-router, deploy/rspamd/local.d/ — #208 D15–D22)

# Milter for Postfix (smtpd_milters = inet:127.0.0.1:11332). The proxy
# scans the message itself (self_scan), no separate upstream.
bind_socket = "127.0.0.1:11332";
milter = yes;
timeout = 120s;
upstream "local" {
  default = yes;
  self_scan = yes;
}
