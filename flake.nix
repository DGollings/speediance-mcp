{
  description = "speediance-mcp — dev environment (Python + uv + pipx), loaded via direnv";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.05";
    # Only for the packaged app: nixos-26.05 has python3Packages.mcp 1.26,
    # pyproject.toml needs mcp>=2.2, which unstable has.
    unstable.url = "github:NixOS/nixpkgs/nixos-unstable";
  };

  outputs =
    {
      self,
      nixpkgs,
      unstable,
    }:
    let
      lib = nixpkgs.lib;

      systems = [
        "x86_64-linux"
        "aarch64-linux"
        "x86_64-darwin"
        "aarch64-darwin"
      ];
      forAllSystems = f: lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});

      # The dev shell takes dependencies from PyPI into a uv-managed .venv, so
      # pyproject.toml stays the single source of truth and every Python works.
      # nixos-26.05 dropped 3.10, so the oldest version CI tests can't be had here;
      # the py311..py314 shells cover the rest of the matrix.
      mkDevShell =
        pkgs: python:
        pkgs.mkShell {
          packages = [
            python
            pkgs.uv
            pkgs.pipx

            pkgs.gh # PRs and forks
            pkgs.jq # poking at Speediance's JSON responses
            pkgs.ruff # lint/format on demand (not enforced: the repo has no config)
            pkgs.nixfmt # `nix fmt`
            # Debug the server by hand:
            #   npx @modelcontextprotocol/inspector speediance-mcp
            pkgs.nodejs
          ];

          env = {
            # Use the nix Python, never let uv download its own.
            UV_PYTHON = "${python}/bin/python";
            UV_PYTHON_DOWNLOADS = "never";
            UV_PROJECT_ENVIRONMENT = ".venv";
          };

          shellHook = ''
            # Recreate the venv when the interpreter changes (switching shells,
            # or a nixpkgs bump that GC'd the old store path).
            if [ ! -x .venv/bin/python ] \
              || [ "$(readlink -f .venv/bin/python)" != "$(readlink -f "$UV_PYTHON")" ]; then
              rm -rf .venv
              uv venv --quiet .venv
            fi

            # Editable install; re-run only when pyproject.toml changes.
            stamp=.venv/.pyproject.sha256
            hash=$(sha256sum pyproject.toml | cut -d' ' -f1)
            if [ "$(cat "$stamp" 2>/dev/null)" != "$hash" ]; then
              uv pip install --quiet --python .venv/bin/python -e . && echo "$hash" > "$stamp"
            fi

            export VIRTUAL_ENV="$PWD/.venv"
            export PATH="$VIRTUAL_ENV/bin:$PATH"

            echo "speediance-mcp dev shell ($(python --version)) — test: python -m unittest discover -s tests -t . -v"
          '';
        };
    in
    {
      # `nix run github:labatt/speediance-mcp` / `nix profile install ...`
      packages = forAllSystems (
        pkgs:
        let
          upkgs = unstable.legacyPackages.${pkgs.stdenv.hostPlatform.system};
          version = (lib.importTOML ./pyproject.toml).project.version;
        in
        rec {
          speediance-mcp = upkgs.python3Packages.buildPythonApplication {
            pname = "speediance-mcp";
            inherit version;
            pyproject = true;
            src = lib.cleanSource ./.;
            build-system = [ upkgs.python3Packages.hatchling ];
            dependencies = [ upkgs.python3Packages.mcp ];
            # Tests import `tests.fixtures`, so run unittest from the source root.
            checkPhase = ''
              runHook preCheck
              python -m unittest discover -s tests -t .
              runHook postCheck
            '';
            pythonImportsCheck = [ "speediance_mcp" ];
            meta = {
              description = "Unofficial MCP server for Speediance Gym Monster training data";
              license = lib.licenses.mit;
              mainProgram = "speediance-mcp";
            };
          };
          default = speediance-mcp;
        }
      );

      apps = forAllSystems (pkgs: {
        default = {
          type = "app";
          program = lib.getExe self.packages.${pkgs.stdenv.hostPlatform.system}.default;
        };
      });

      checks = forAllSystems (pkgs: {
        package = self.packages.${pkgs.stdenv.hostPlatform.system}.default;
      });

      devShells = forAllSystems (pkgs: {
        default = mkDevShell pkgs pkgs.python313;
        py311 = mkDevShell pkgs pkgs.python311;
        py312 = mkDevShell pkgs pkgs.python312;
        py313 = mkDevShell pkgs pkgs.python313;
        py314 = mkDevShell pkgs pkgs.python314;
      });

      formatter = forAllSystems (pkgs: pkgs.nixfmt);
    };
}
