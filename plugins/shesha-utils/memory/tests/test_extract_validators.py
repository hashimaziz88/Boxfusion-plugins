import json
import unittest

from . import ENGINE  # noqa: F401
from shmem.extractors import validators
from tests.csharp_repo import context

VALIDATOR = """
namespace Shop.Domain
{
    public static class Messages { public const string NameRequired = "Name is required."; }

    /// <summary>Order rules.</summary>
    public class OrderValidator : AbstractValidator<Order>
    {
        public OrderValidator()
        {
            RuleFor(x => x.Name).NotEmpty().MaximumLength(200).WithMessage("A name is needed.");
            RuleFor(x => x.Code)
                .NotEmpty()
                .WithMessage(Messages.NameRequired);
            RuleFor(x => x.Total)
                .Must(total =>
                {
                    if (total > 10) { return LAMBDA_BODY_MARKER; }
                    return true;
                })
                .When(x => x.IsActive);
            When(x => x.Kind == 2, () =>
            {
                RuleFor(x => x.Lines).NotEmpty();
            });
            RuleFor(x => x).CustomAsync(async (o, c, t) => { await Task.Delay(1); });
        }
    }

    public class OrderDtoValidator : AbstractValidator<Dtos.OrderDto>
    {
        public OrderDtoValidator() { RuleFor(x => x.Name).NotNull(); }
    }
}
"""


class ValidatorTests(unittest.TestCase):
    def setUp(self):
        ctx = context({"Shop.Domain/Shop.Domain.csproj": "", "Shop.Domain/V.cs": VALIDATOR}, {"Order": {}})
        self.rows = {r["name"]: r for r in validators.extract(ctx)["validators"]}
        self.rules = self.rows["OrderValidator"]["rules"]

    def test_entity_validator_rules(self):
        v = self.rows["OrderValidator"]
        self.assertEqual((v["target"], v["target_kind"], v["summary"]), ("Order", "entity", "Order rules."))
        self.assertEqual(self.rules[0], {"property": "Name", "checks": ["NotEmpty", "MaximumLength(200)"],
                                         "message": "A name is needed.", "conditional": False, "async": False})
        self.assertEqual(len(self.rules), 5)

    def test_dto_target_kind_other(self):
        self.assertEqual((self.rows["OrderDtoValidator"]["target"], self.rows["OrderDtoValidator"]["target_kind"]),
                         ("OrderDto", "other"))

    def test_message_const_kept_as_name(self):
        self.assertEqual(self.rules[1]["message"], "Messages.NameRequired")

    def test_multiline_chain_with_lambda_braces(self):
        total = self.rules[2]
        self.assertEqual((total["property"], total["checks"], total["conditional"]), ("Total", ["Must"], True))
        lines = self.rules[3]
        self.assertEqual((lines["property"], lines["conditional"]), ("Lines", True))
        whole = self.rules[4]
        self.assertEqual((whole["property"], whole["checks"], whole["async"]), ("(whole)", ["CustomAsync"], True))

    def test_lambda_body_not_stored(self):
        self.assertNotIn("LAMBDA_BODY_MARKER", json.dumps(self.rows))


if __name__ == "__main__":
    unittest.main()
