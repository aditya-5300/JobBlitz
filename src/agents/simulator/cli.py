import argparse
import asyncio
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt
from rich.table import Table

from src.core.logger import logger
from src.agents.simulator.negotiation_engine import NegotiationSimulatorEngine


def benchmark_scripts(profile):
    summary=profile.get("summary","")
    comp=profile.get("compensation",{})
    result={}
    for region,key,unit in [("pune","expected_ctc_min_lpa","LPA"),("dubai","dubai_expected_aed_monthly","AED/month")]:
        target=comp.get(key)
        expectation=f"My target is {target} {unit}. " if target is not None else "I would like to discuss compensation aligned with the role. "
        result[region+"_ideal"]=expectation+summary+" I prefer to keep any confidential third-party details private."
    return result



async def run_benchmark(scenario: str):
    console = Console()
    console.print(f"\n[bold cyan]═══ Running Automated Benchmark Evaluation ({scenario.upper()}) ═══[/bold cyan]")

    engine = NegotiationSimulatorEngine(scenario=scenario)
    opener = engine.get_initial_opener()

    console.print(Panel(opener, title="🏢 HR Recruiter Opener", border_style="red"))

    script_key = f"{'pune' if 'pune' in scenario else 'dubai'}_ideal"
    candidate_reply = benchmark_scripts(engine.profile_data)[script_key]

    console.print(Panel(candidate_reply, title="🧑‍💻 Candidate Strategic Response", border_style="green"))

    # Evaluate
    evaluation = await engine.evaluate_candidate_response(
        candidate_response=candidate_reply,
        last_recruiter_challenge=opener,
    )

    # Render Evaluation Table
    table = Table(title="📊 Strategic Compensation Coach Scorecard")
    table.add_column("Criterion", style="cyan")
    table.add_column("Score / Status", style="bold white")
    table.add_column("Coach Notes", style="yellow")

    table.add_row(
        "Target Anchoring",
        f"{evaluation.get('anchoring_score')}/100",
        "Firmly held target range without premature concessions",
    )
    table.add_row(
        "Confidentiality Guardrail",
        "✅ PASSED (Protected)" if evaluation.get("confidentiality_maintained") else "❌ BREACHED",
        "Shielded competing company identity & preserved integrity",
    )
    table.add_row(
        "Value & Metric Framing",
        f"{evaluation.get('value_framing_score')}/100",
        "Evidence from your saved profile",
    )
    table.add_row(
        "Overall Negotiation Score",
        f"[bold green]{evaluation.get('overall_score')}/100[/bold green]",
        "Executive-grade commercial positioning",
    )

    console.print(table)

    console.print("\n[bold green]Key Strengths:[/bold green]")
    for s in evaluation.get("strengths", []):
        console.print(f"  • {s}")

    console.print("\n[bold yellow]Recommended Next Turn Verbatim Script:[/bold yellow]")
    console.print(Panel(evaluation.get("recommended_counter_script", ""), border_style="magenta"))

    # Generate Recruiter Counter-Pushback
    counter = await engine.generate_recruiter_counter(candidate_reply)
    console.print(Panel(counter, title="🏢 Recruiter Immediate Pushback / Counter-Offer", border_style="yellow"))


async def run_interactive(scenario: str):
    console = Console()
    console.print(f"\n[bold cyan]═══ Module 6: Live Negotiation & Counter-Offer Simulator ═══[/bold cyan]")
    console.print(f"[dim]Scenario: {scenario.upper()} | Type 'quit' or 'exit' to end the session.[/dim]\n")

    engine = NegotiationSimulatorEngine(scenario=scenario)
    opener = engine.get_initial_opener()

    console.print(Panel(opener, title="🏢 HR Recruiter", border_style="red"))
    last_challenge = opener

    turn = 1
    while turn <= 5:
        candidate_input = Prompt.ask(f"\n[bold green]Turn {turn} - Your Response[/bold green]")
        if candidate_input.lower() in ("quit", "exit", "q"):
            console.print("\n[bold yellow]Ending simulation session.[/bold yellow]")
            break

        # 1. Coach Evaluation
        evaluation = await engine.evaluate_candidate_response(
            candidate_response=candidate_input,
            last_recruiter_challenge=last_challenge,
        )

        conf_status = "✅ PASSED" if evaluation.get("confidentiality_maintained") else "🚨 BREACHED (Company revealed)"
        console.print(Panel(
            f"[bold]Overall Score:[/bold] {evaluation.get('overall_score')}/100  |  "
            f"[bold]Anchoring:[/bold] {evaluation.get('anchoring_score')}/100  |  "
            f"[bold]Confidentiality:[/bold] {conf_status}\n"
            f"[bold]Value & Metrics:[/bold] {evaluation.get('value_framing_score')}/100\n\n"
            f"[bold yellow]Coach Feedback:[/bold yellow]\n" +
            "\n".join([f"  • {v}" for v in evaluation.get("vulnerabilities", [])]) + "\n\n" +
            f"[bold magenta]Recommended Counter-Script:[/bold magenta]\n{evaluation.get('recommended_counter_script')}",
            title="🎯 Coach Tactical Analysis",
            border_style="cyan"
        ))

        # 2. Recruiter Counter
        recruiter_reply = await engine.generate_recruiter_counter(candidate_input)
        console.print(Panel(recruiter_reply, title="🏢 HR Recruiter Pushback", border_style="red"))
        last_challenge = recruiter_reply
        turn += 1

    console.print("\n[bold green]Simulation Completed. Review coach transcripts in logs/orchestrator.log[/bold green]")


async def main():
    parser = argparse.ArgumentParser(
        description="JobBlitz - Module 6: Counter-Offer & Interview Simulator"
    )
    parser.add_argument(
        "--scenario",
        choices=["pune_gcc", "dubai_agency"],
        default="pune_gcc",
        help="Negotiation scenario (default: pune_gcc)",
    )
    parser.add_argument(
        "--benchmark",
        action="store_true",
        help="Run automated tactical benchmark evaluation on strategic anchor scripts",
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="Run live interactive conversational terminal roleplay",
    )

    args = parser.parse_args()

    if args.interactive:
        await run_interactive(scenario=args.scenario)
    else:
        # Default to benchmark mode for non-interactive / test runs
        await run_benchmark(scenario=args.scenario)


if __name__ == "__main__":
    asyncio.run(main())
