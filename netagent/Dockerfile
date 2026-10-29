# Recipe for the netagent image.
# Dockerfile reference: https://docs.docker.com/reference/dockerfile/

# Start from Alpine, a very small Linux.
FROM alpine:3.20

# iproute2 gives us "tc" (adds delay); iptables gives us the byte counters.
RUN apk add --no-cache iproute2 iptables

# Put the script in the image as the command "netagent" and make it runnable.
COPY netagent.sh /usr/local/bin/netagent
RUN chmod +x /usr/local/bin/netagent

# When the container starts: set up delay + counters, then stay running.
CMD ["netagent", "run"]
