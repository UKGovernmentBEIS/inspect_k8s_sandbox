# Sourced by post-create.sh and post-start.sh.
# One minikube profile per checkout, so several devcontainers on one host don't fight
# over the default "minikube" cluster. Profile names allow only [A-Za-z0-9-].
MINIKUBE_PROFILE=$(basename "$PWD" | tr -c 'A-Za-z0-9-\n' '-')
# cilium install takes the profile as its cluster name: 32 characters at most. The hash
# keeps two long names with a common prefix apart.
if [ "${#MINIKUBE_PROFILE}" -gt 32 ]; then
  MINIKUBE_PROFILE="${MINIKUBE_PROFILE:0:23}-$(printf %s "$MINIKUBE_PROFILE" | sha256sum | cut -c1-8)"
fi
export MINIKUBE_PROFILE
