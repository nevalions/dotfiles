if [[ -n "${HOME:-}" ]]; then
  typeset -U path PATH
  [[ -d "$HOME/.gemini/antigravity-cli/bin" ]] && path=("$HOME/.gemini/antigravity-cli/bin" $path)
  path=("$HOME/.local/bin" $path)
  export PATH
fi
