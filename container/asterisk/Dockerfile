# A plain Asterisk to stand between a telephone provider and the bridge. It
# carries no configuration: mount one over /etc/asterisk.
FROM alpine:3.25@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e

RUN apk add --no-cache 'asterisk~22.11' && rm -r /etc/asterisk

USER 10001:10001
CMD ["asterisk", "-f", "-C", "/etc/asterisk/asterisk.conf"]
