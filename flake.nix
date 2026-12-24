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
						fileset = pkgs.lib.fileset.unions [
							./loop.py ./config.py ./errors.py ./prompts.py ./display.py
							./maki.py ./gitops.py ./agda.py ./tasks.py ./workflow.py
							./test_loop.py ./test_display.py ./test_maki.py ./test_gitops.py
							./test_agda.py ./test_tasks.py ./test_workflow.py
						];
					};
				} ''
					cd $src
					python3 -m unittest discover -v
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
