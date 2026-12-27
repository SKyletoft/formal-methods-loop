{
	inputs = {
		nixpkgs.url     = "github:nixos/nixpkgs/nixpkgs-unstable";
		flake-utils.url = "github:numtide/flake-utils";
	};

	outputs = { self, nixpkgs, flake-utils }:
		flake-utils.lib.eachDefaultSystem(system:
			let
				pkgs = import nixpkgs { inherit system; };
				python = pkgs.python314.withPackages (ps: [ ps.textual ]);

				devBuildInputs = with pkgs; [ python git ];

				sources = pkgs.lib.fileset.unions [
					./loop.py ./config.py ./errors.py ./prompts.py ./display.py
					./maki.py ./gitops.py ./agda.py ./checks.py ./tasks.py ./workflow.py
					./tui.py
				];
				testSources = pkgs.lib.fileset.unions [
					./test_loop.py ./test_display.py ./test_maki.py ./test_gitops.py
					./test_agda.py ./test_checks.py ./test_tasks.py ./test_workflow.py
					./test_tui.py
				];
				all = pkgs.lib.fileset.unions [ sources testSources ];
				src = pkgs.lib.fileset.toSource { root = ./.; fileset = sources; };
				testsSrc = pkgs.lib.fileset.toSource { root = ./.; fileset = all; };

				loop = pkgs.writeShellApplication {
					name = "fmloop";
					runtimeInputs = [ python pkgs.git ];
					text = ''
						exec ${python}/bin/python3 ${src}/loop.py "$@"
					'';
				};

				tests = pkgs.runCommand "fmloop-tests" {
					nativeBuildInputs = [ python ];
					src = testsSrc;
				} ''
					cd $src
					python3 -m unittest discover -v
					touch $out
				'';

				testsApp = pkgs.writeShellScriptBin "fmloop-tests" ''
					cd ${testsSrc}
					exec ${python}/bin/python3 -m unittest discover -v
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
				apps.tests = {
					type = "app";
					program = "${testsApp}/bin/fmloop-tests";
				};
			}
		);
}