FROM alpine:3.19
RUN apk add --no-cache dnsmasq
# Start as the package user because Compose drops SETUID and SETGID.
USER dnsmasq
ENTRYPOINT ["dnsmasq"]
