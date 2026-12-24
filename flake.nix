{
	inputs = {
		nixpkgs.url     = "github:nixos/nixpkgs/nixpkgs-unstable";
		flake-utils.url = "github:numtide/flake-utils";
	};

	outputs = { self, nixpkgs, flake-utils }:
		flake-utils.lib.eachDefaultSystem(system:
			let
				pkgs = import nixpkgs { inherit system; };

				devBuildInputs = with pkgs; [ python3 git ];
				custom-agda = pkgs.agda.withPackages (p: with p; [ standard-library ]);

				loop = pkgs.writeShellApplication {
					name = "fmloop";
					runtimeInputs = [ pkgs.python3 pkgs.git ];
					text = ''
						exec ${pkgs.python3}/bin/python3 ${./loop.py} "$@"
					'';
				};

				tests = pkgs.runCommand "fmloop-tests" {
					nativeBuildInputs = [ pkgs.python3 ];
					src = pkgs.lib.fileset.toSource {
						root = ./.;
						fileset = pkgs.lib.fileset.unions [ ./loop.py ./test_loop.py ];
					};
				} ''
					cd $src
					python3 -m unittest test_loop -v
					touch $out
				'';
			in {
				devShells.default = pkgs.mkShell {
					packages = devBuildInputs;
				};

				packages.default = loop;
				packages.tests = tests;
				checks.tests = tests;
				apps.default = {
					type = "app";
					program = "${loop}/bin/fmloop";
				};
			}
		);
}
