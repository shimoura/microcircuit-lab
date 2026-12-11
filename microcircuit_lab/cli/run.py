"""
``microcircuit-lab run``: simulate a network and plot the results, or plot a
finished run again with ``--run-dir``.

The plots (raster, firing rates, ...) and their ``--<plot>`` flags come from
the plot registry. Plots of your own in the ``analyses/`` folder of your
project are included, so run the command from the project folder.
"""

import argparse
import logging
import sys
from typing import Any, get_args

import matplotlib
import matplotlib.pyplot as plt

from microcircuit_lab import Simulation, read_run
from microcircuit_lab.analysis import (
    PLOT_REGISTRY,
    call_plot,
    check_reference_rates,
    check_unknown_plot_sections,
    discover_plots,
    list_areas,
    plot_enabled_in_config,
    select_populations,
)
from microcircuit_lab.backends import BackendName, get_backend
from microcircuit_lab.config.analysis import AnalysisConfig
from microcircuit_lab.run_folder.write import empty_directory


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="microcircuit-lab run",
        description="Simulate a network and plot it, or re-plot a finished run.",
    )
    parser.add_argument(
        "--config-dir",
        default="configs",
        help="Folder holding network/, simulation/ and analysis/ (default: configs).",
    )
    parser.add_argument(
        "--network", default=None, help="Name of the network to simulate: a folder in <config-dir>/network/."
    )
    parser.add_argument(
        "--simulation",
        default=None,
        help="Simulation settings to use: <config-dir>/simulation/<name>.yaml. Default: "
        "the network's name; if that file is missing, defaults are used, with a "
        "warning. A name given here must exist.",
    )
    parser.add_argument(
        "--run-dir",
        default=None,
        help="Re-plot a finished run (e.g. output/toy/<timestamp>) without "
        "simulating again. Use it instead of --network.",
    )
    parser.add_argument(
        "--backend",
        default=None,
        choices=get_args(BackendName),
        help="Simulator to run the network with. Overrides the simulation file's "
        "backend.name (default: nest).",
    )
    parser.add_argument(
        "--brian2-device",
        default=None,
        choices=["runtime", "cpp_standalone"],
        help="With Brian2: 'runtime' runs the network from Python (default), "
        "'cpp_standalone' compiles it to C++ and runs it with the simulation's threads. "
        "Overrides the simulation file's backend.options.",
    )
    parser.add_argument(
        "--brian2-codegen-target",
        default=None,
        choices=["auto", "cython", "numpy"],
        help="With Brian2 and the runtime device: 'auto' (Brian2's default) compiles "
        "the code with Cython, once per kind of network; 'numpy' compiles nothing and runs "
        "slower. Overrides the simulation file's backend.options.",
    )
    parser.add_argument(
        "--nest-modules",
        nargs="+",
        default=None,
        help="With NEST: compiled NEST modules (e.g. made by NESTML) to install before "
        "the network is built, for the models neurons.yaml and synapses.yaml name.",
    )
    parser.add_argument(
        "--extensions",
        nargs="+",
        default=None,
        help="Python modules that define models or distributions for the simulator, besides "
        "the files in extensions/<simulator>/ (extensions/nest/, extensions/brian2/).",
    )
    # Removed: split into --nest-modules and --extensions.
    parser.add_argument("--extension-modules", nargs="+", default=None, help=argparse.SUPPRESS)
    parser.add_argument(
        "--analysis",
        default=None,
        help="Analysis settings to use: <config-dir>/analysis/<name>.yaml. Default: the "
        "network's name; if that file is missing, defaults are used, with a warning. "
        "A name given here must exist.",
    )
    parser.add_argument(
        "--begin", type=float, default=None,
        help="Analysis start time in ms. Overrides the analysis file.",
    )
    parser.add_argument(
        "--end", type=float, default=None,
        help="Analysis end time in ms. Overrides the analysis file.",
    )
    parser.add_argument(
        "--area",
        default=None,
        help="Multi-area networks: plot this area only (plots/<area>/), or 'together' for one set "
        "with every population (plots/). Omitted: one set of plots per area. Overrides the analysis file.",
    )
    parser.add_argument(
        "--reference",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Show the reference firing rates in the plots. Overrides the analysis file.",
    )
    for name in PLOT_REGISTRY:
        flag = name.replace("_", "-")
        parser.add_argument(
            f"--{flag}", action=argparse.BooleanOptionalAction, default=None,
            help=f"Make (or skip, with --no-{flag}) the {name} plot. Overrides the analysis file.",
        )
    parser.add_argument(
        "--validate-reference",
        action="store_true",
        help="Compare the simulated rates with the network's reference rates and print "
        "pass or fail. Does not change the exit code; skipped if the network has no "
        "reference rates.",
    )
    parser.add_argument(
        "--reference-rtol",
        type=float,
        default=0.5,
        help="Relative tolerance for --validate-reference.",
    )
    parser.add_argument(
        "--show",
        action="store_true",
        help="Also open the plots in windows (they are always saved).",
    )

    args = parser.parse_args(argv)
    if args.extension_modules is not None:
        parser.error(
            "--extension-modules was split in two: --nest-modules for compiled NEST modules "
            "(e.g. from NESTML), --extensions for Python modules with models or distributions."
        )
    if bool(args.network) == bool(args.run_dir):
        parser.error("Pass exactly one of --network or --run-dir.")
    if args.area == "all":
        parser.error("--area all was removed: omit --area for one set of plots per area.")
    if args.run_dir is not None:
        simulation_flags = {
            "--simulation": args.simulation,
            "--backend": args.backend,
            "--brian2-device": args.brian2_device,
            "--brian2-codegen-target": args.brian2_codegen_target,
            "--nest-modules": args.nest_modules,
            "--extensions": args.extensions,
        }
        given = [flag for flag, value in simulation_flags.items() if value is not None]
        if given:
            parser.error(
                f"{', '.join(given)} only apply when simulating (--network); "
                "--run-dir only plots a finished run."
            )
    return args


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    # Before parsing: the --<plot> flags are built from PLOT_REGISTRY.
    discover_plots()

    args = _parse_args(argv)

    # The plots are saved as files, which needs no screen: without --show, matplotlib
    # draws off screen (Agg). A window would also limit a figure to 32,767 pixels a side.
    if not args.show:
        matplotlib.use("Agg")

    if args.run_dir is not None:
        run_dir = args.run_dir
    else:
        backend_options: dict[str, Any] = {}
        if args.nest_modules:
            backend_options["nest_modules"] = args.nest_modules
        if args.extensions:
            backend_options["extensions"] = args.extensions
        brian2_options = {
            "device": args.brian2_device,
            "codegen_target": args.brian2_codegen_target,
        }
        brian2_options = {name: value for name, value in brian2_options.items() if value is not None}
        backend_options.update(brian2_options)
        try:
            simulation = Simulation.from_yaml(
                config_dir=args.config_dir,
                network_name=args.network,
                simulation_name=args.simulation,
                backend=args.backend,
                backend_options=backend_options,
            )
            # The simulator must be installed. A missing or wrong file, a wrong
            # config or a missing simulator: the message alone, not a traceback.
            get_backend(simulation.backend_name)
        except (FileNotFoundError, ModuleNotFoundError, ValueError) as error:
            sys.exit(str(error))
        if brian2_options and simulation.backend_name != "brian2":
            sys.exit(
                "--brian2-device and --brian2-codegen-target need the brian2 "
                f"backend (this run uses {simulation.backend_name})."
            )
        if args.nest_modules and simulation.backend_name != "nest":
            sys.exit(
                f"--nest-modules needs the nest backend (this run uses {simulation.backend_name})."
            )
        simulation.run()
        # With MPI, the first process alone plots.
        if not simulation.is_main_process:
            return
        run_dir = simulation.output_dir
        # A run folder used again (output.overwrite) has the plots of the earlier run.
        empty_directory(run_dir / "plots")

    # The plots read the run folder, as your own analyses do.
    try:
        run = read_run(run_dir)
    except (FileNotFoundError, ValueError) as error:
        sys.exit(str(error))

    analysis_config = AnalysisConfig.from_yaml(
        config_dir=args.config_dir,
        network_name=run.metadata["network_name"],
        analysis_name=args.analysis,
    )
    check_unknown_plot_sections(analysis_config)

    begin = args.begin if args.begin is not None else analysis_config.begin
    end = args.end if args.end is not None else analysis_config.end
    area = args.area if args.area is not None else analysis_config.area
    show_reference = (
        args.reference if args.reference is not None else analysis_config.show_reference
    )

    print(f"Run directory: {run.folder}")

    # An area's plots always go to plots/<area>/: without an area, one set per area (none for a
    # network without areas); "together", one set with every population (the plots' area None).
    if area == "together":
        areas, area = [], None
    elif area is None:
        areas = list_areas(run)
        # The areas come from the population names: say which were read, so a name
        # with "__" for something else (not an area) shows at once.
        if areas:
            counts = ", ".join(f"{a} ({len(select_populations(run, None, a))} populations)" for a in areas)
            print(f"Plots per area (the <area> in <area>__<population> names): {counts}")
    else:
        areas = [area]
    plot_targets = [(a, run.folder / "plots" / a) for a in areas] or [(None, run.folder / "plots")]

    spike_recording = run.simulation.recording.spike_recording
    if not spike_recording:
        print("recording.spike_recording is false: the plots need spikes, so none were made.")

    for name, spec in PLOT_REGISTRY.items():
        if not spike_recording:
            break
        plot_config = analysis_config.plot_config(name, spec.config_cls)
        cli_override = getattr(args, name)
        enabled = (
            cli_override if cli_override is not None else plot_enabled_in_config(plot_config)
        )
        if not enabled:
            continue

        for plot_area, plots_dir in plot_targets:
            save_path = plots_dir / spec.filename
            save_path.parent.mkdir(parents=True, exist_ok=True)
            call_plot(
                spec, run,
                begin=begin, end=end, area=plot_area, style=analysis_config.style,
                config=plot_config, save_path=save_path, show=args.show,
                show_reference=show_reference,
            )
            if not args.show:
                plt.close("all")

    if spike_recording:
        print(f"Plots saved under: {run.folder / 'plots'}")
        print(
            "Re-plot without re-simulating: "
            f"microcircuit-lab run --run-dir {run.folder}"
        )

    if args.validate_reference:
        reference = run.reference
        if not spike_recording:
            print("\nNo spikes were recorded -- skipping --validate-reference.")
        elif reference is None or not reference.full_mean_rates:
            print("\nNo reference.full_mean_rates on this network -- skipping --validate-reference.")
        else:
            try:
                deviations = check_reference_rates(
                    run, begin=begin, end=end, area=area,
                    rtol=args.reference_rtol,
                )
                print(f"\nReference check passed (rtol={args.reference_rtol:.0%}):")
                for name, dev in deviations.items():
                    print(f"  {name:>12}  {dev:+.1%}")
            except AssertionError as exc:
                print(f"\nReference check FAILED: {exc}")

