{
	inputs = {
		nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
		flake-utils.url = "github:numtide/flake-utils";
		rust-overlay.url = "github:oxalica/rust-overlay";
		rust-overlay.inputs.nixpkgs.follows = "nixpkgs";
	};

	outputs = { self, nixpkgs, flake-utils, rust-overlay }:
		flake-utils.lib.eachDefaultSystem(system:
			let
				pkgs = import nixpkgs {
					inherit system;
					overlays = [ (import rust-overlay) ];
				};
				rustToolchain = pkgs.rust-bin.stable."1.99.0".default.override {
					extensions = [ "rust-src" "rust-analyzer" ];
				};

				rustPlatform = pkgs.makeRustPlatform {
					cargo = rustToolchain;
					rustc = rustToolchain;
				};

				cargoVendor = pkgs.runCommand "fmloop-cargo-vendor" {
					nativeBuildInputs = [ pkgs.gnutar pkgs.gzip ];
				} ''
					mkdir -p $out
					tar -xzf ${./vendor.tar.gz} -C $out --strip-components=1
					cp ${./Cargo.lock} $out/Cargo.lock
				'';

				devBuildInputs = [
					rustToolchain
					pkgs.git
				];
			in {
				devShells.default = pkgs.mkShell {
					packages = devBuildInputs;
				};

				packages.default = rustPlatform.buildRustPackage {
					pname = "fmloop";
					version = "0.1.0";
					src = ./.;
					cargoLock.lockFile = ./Cargo.lock;
					cargoDeps = cargoVendor;
					nativeBuildInputs = [ pkgs.git ];
					meta.mainProgram = "fmloop";
				};

				packages.tests = self.packages.${system}.default;

				checks.tests = self.packages.${system}.default;

				apps.default = {
					type = "app";
					program = "${self.packages.${system}.default}/bin/fmloop";
				};
			}
		);
}
