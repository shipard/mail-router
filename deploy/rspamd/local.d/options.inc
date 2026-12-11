# spravuje shpd-mail, přepíše upgrade; vlastní úpravy do /etc/rspamd/override.d/
# (shipard-mail-router, deploy/rspamd/local.d/ — #208 D15–D22)

# DNS through the local unbound: RBL/URIBL answers are refused to public
# resolvers (the distribution resolver forwards to them).
dns {
  nameserver = ["127.0.0.1:53"];
}
