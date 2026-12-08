from django.core.management.base import BaseCommand, CommandError
from wit.evals import GOLDEN_CASES, check_response
from wit.services import WitService


class Command(BaseCommand):
    help = (
        "Generate a response for each golden humor case with the configured "
        "provider and check it against the quality rules. Makes real LLM calls."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--persona", help="Only run the cases for this persona slug."
        )

    def handle(self, *args, **options):
        slug = options["persona"]
        cases = [c for c in GOLDEN_CASES if slug is None or c.persona == slug]
        if not cases:
            raise CommandError(f"No golden cases for persona {slug!r}.")

        failed = 0
        for case in cases:
            result = WitService.generate(slug=case.persona, user_input=case.user_input)
            failures = check_response(case, result["response"])
            label = f"{case.persona} / {case.user_input!r}"
            if failures:
                failed += 1
                self.stdout.write(self.style.ERROR(f"FAIL {label}"))
                self.stdout.write(f"     {result['response']}")
                for failure in failures:
                    self.stdout.write(f"     - {failure}")
            else:
                self.stdout.write(self.style.SUCCESS(f"PASS {label}"))

        self.stdout.write(f"{len(cases) - failed}/{len(cases)} cases passed")
        if failed:
            raise CommandError(f"{failed} of {len(cases)} eval cases failed.")
