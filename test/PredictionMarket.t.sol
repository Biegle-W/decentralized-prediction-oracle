// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Base} from "./Base.sol";
import {EventOracle} from "../src/EventOracle.sol";
import {PredictionMarket} from "../src/PredictionMarket.sol";

/// @dev Trader contract that tries to call claim() again from its receive hook.
contract ReentrantTrader {
    PredictionMarket private immutable market;
    uint256 private caseId;
    bool public reentryBlocked;
    uint256 public received;

    constructor(PredictionMarket market_) {
        market = market_;
    }

    function buy(uint256 id, EventOracle.Answer side) external payable {
        caseId = id;
        market.buy{value: msg.value}(id, side);
    }

    function claim() external {
        market.claim(caseId);
    }

    receive() external payable {
        received += msg.value;
        if (received == msg.value) {
            try market.claim(caseId) {} catch Error(string memory reason) {
                reentryBlocked = keccak256(bytes(reason)) == keccak256("Nothing to claim");
            }
        }
    }
}

contract PredictionMarketTest is Base {
    function setUp() public {
        deploy();
        registerJurors(13);
    }

    function settleUnchallenged(uint256 id, EventOracle.Answer answer) private {
        toCutoff(id);
        propose(id, answer, 95);
        vm.warp(oracle.getCase(id).challengeEnd);
        oracle.finalize(id);
    }

    function testBuyRecordsPositionAndPools() public {
        uint256 id = createCase();
        buy(TRADER1, id, EventOracle.Answer.Yes, 2 ether);
        buy(TRADER1, id, EventOracle.Answer.No, 1 ether);
        buy(TRADER1, id, EventOracle.Answer.Yes, 1 ether);
        (uint256 yes, uint256 no) = market.positionOf(id, TRADER1);
        require(yes == 3 ether && no == 1 ether, "position");
        require(market.pool(id, EventOracle.Answer.Yes) == 3 ether, "yes pool");
        require(market.pool(id, EventOracle.Answer.No) == 1 ether, "no pool");
        require(market.stakeOf(id, EventOracle.Answer.Yes, TRADER1) == 3 ether, "stakeOf");
        require(market.hasTraded(TRADER1) && !market.hasTraded(TRADER2), "hasTraded");
        require(address(market).balance == 4 ether, "balance");
    }

    function testInvalidOrders() public {
        uint256 id = createCase();
        vm.deal(TRADER1, 1 ether);
        vm.expectRevert(bytes("Invalid order"));
        vm.prank(TRADER1);
        market.buy{value: 1 ether}(id, EventOracle.Answer.Unresolved);
        vm.expectRevert(bytes("Invalid order"));
        vm.prank(TRADER1);
        market.buy(id, EventOracle.Answer.Yes);
        vm.expectRevert(bytes("Unknown case"));
        vm.prank(TRADER1);
        market.buy{value: 1 ether}(id + 1, EventOracle.Answer.Yes);
    }

    /// Trading closes at the cutoff, before the LLM proposal is posted.
    function testMarketClosesAtCutoff() public {
        uint256 id = createCase();
        buy(TRADER1, id, EventOracle.Answer.Yes, 1 ether); // BeforeCutoff
        vm.warp(oracle.getCase(id).cutoff - 1);
        buy(TRADER2, id, EventOracle.Answer.No, 1 ether); // last second before the cutoff
        toCutoff(id);
        require(oracle.phase(id) == EventOracle.Phase.Proposal, "proposal phase");
        vm.deal(TRADER1, 1 ether);
        vm.expectRevert(bytes("Market closed"));
        vm.prank(TRADER1);
        market.buy{value: 1 ether}(id, EventOracle.Answer.Yes); // the LLM has not posted yet
        propose(id, EventOracle.Answer.Yes, 95);
        vm.expectRevert(bytes("Market closed"));
        vm.prank(TRADER1);
        market.buy{value: 1 ether}(id, EventOracle.Answer.Yes);
        require(address(market).balance == 2 ether, "only stakes before the cutoff");
    }

    function testResolverCannotTrade() public {
        uint256 id = createCase(); // BeforeCutoff: the market is open
        vm.deal(RESOLVER, 1 ether);
        vm.expectRevert(bytes("Resolver cannot trade"));
        vm.prank(RESOLVER);
        market.buy{value: 1 ether}(id, EventOracle.Answer.Yes);
    }

    function testVerifierCannotTrade() public {
        uint256 id = createCase();
        vm.deal(REGISTRAR, 1 ether);
        vm.expectRevert(bytes("Verifier cannot trade"));
        vm.prank(REGISTRAR);
        market.buy{value: 1 ether}(id, EventOracle.Answer.Yes);
    }

    /// Bets placed while fewer than 10 jurors exist are never stuck behind an answer nobody can
    /// dispute: the LLM cannot propose, the case ends Unresolved and every trader is refunded.
    function testTooFewJurorsRefundsEveryone() public {
        deploy();
        registerJurors(9);
        uint256 id = createCase();
        buy(TRADER1, id, EventOracle.Answer.Yes, 2 ether);
        buy(TRADER2, id, EventOracle.Answer.No, 1 ether);
        toCutoff(id);
        bytes memory sig = signProposal(RESOLVER_KEY, id, EventOracle.Answer.Yes, 95, DIGEST, ATTESTATION, MODEL, REPORT);
        vm.expectRevert(bytes("Not enough jurors"));
        oracle.proposeLLM(id, EventOracle.Answer.Yes, 95, DIGEST, ATTESTATION, MODEL, REPORT, sig);
        vm.warp(oracle.getCase(id).proposalEnd);
        oracle.finalize(id);
        require(claim(TRADER1, id) == 2 ether && claim(TRADER2, id) == 1 ether, "refunds");
    }

    function testMarketClosedAfterProposalWindowExpires() public {
        uint256 id = createCase();
        vm.warp(oracle.getCase(id).proposalEnd); // no proposal: phase Ready
        vm.deal(TRADER1, 1 ether);
        vm.expectRevert(bytes("Market closed"));
        vm.prank(TRADER1);
        market.buy{value: 1 ether}(id, EventOracle.Answer.Yes);
    }

    function testProRataPayout() public {
        uint256 id = createCase();
        buy(TRADER1, id, EventOracle.Answer.Yes, 3 ether);
        buy(TRADER2, id, EventOracle.Answer.Yes, 1 ether);
        buy(WHALE, id, EventOracle.Answer.No, 4 ether);
        vm.expectRevert(bytes("Not finalized"));
        vm.prank(TRADER1);
        market.claim(id);
        settleUnchallenged(id, EventOracle.Answer.Yes);
        require(claim(TRADER1, id) == 6 ether, "trader 1");
        require(claim(TRADER2, id) == 2 ether, "trader 2");
        vm.expectRevert(bytes("Nothing to claim"));
        vm.prank(WHALE);
        market.claim(id);
        require(address(market).balance == 0, "pool not fully paid");
    }

    function testRefundOnUnresolved() public {
        uint256 id = createCase();
        buy(TRADER1, id, EventOracle.Answer.Yes, 3 ether);
        buy(TRADER1, id, EventOracle.Answer.No, 1 ether);
        buy(TRADER2, id, EventOracle.Answer.No, 2 ether);
        toCutoff(id);
        propose(id, EventOracle.Answer.Unresolved, 60); // escalated: the LLM was unsure
        drawJury(id);
        runVotes(id, [Y, Y, Y, Y, N, Y, Y, N, N, N]); // 4:1 Yes / 2:3 -> NoPanelAgreement
        oracle.finalize(id);
        require(oracle.getCase(id).outcome == EventOracle.Answer.Unresolved, "unresolved");
        require(claim(TRADER1, id) == 4 ether, "both sides refunded");
        require(claim(TRADER2, id) == 2 ether, "refund");
        require(address(market).balance == 0, "balance");
    }

    /// A failed dispute (either reason) leaves the LLM answer in place, so the market pays out on
    /// it instead of refunding.
    function testDisputeThatFailsPaysOutOnLLMAnswer() public {
        uint8[10][2] memory ballots = [
            [Y, Y, Y, Y, N, Y, Y, N, N, N], // 4:1 Yes / 2:3 -> NoPanelAgreement
            [N, N, N, N, NONE, N, N, N, NONE, NONE] // panel 2 reveals only 3 -> InsufficientReveals
        ];
        for (uint256 k; k < 2; ++k) {
            uint256 id = createCase();
            buy(TRADER1, id, EventOracle.Answer.Yes, 3 ether);
            buy(TRADER2, id, EventOracle.Answer.No, 1 ether);
            toCutoff(id);
            propose(id, EventOracle.Answer.Yes, 90);
            openDispute(id, TRADER2);
            drawJury(id);
            runVotes(id, ballots[k]);
            oracle.finalize(id);
            EventOracle.Case memory c = oracle.getCase(id);
            require(c.outcome == EventOracle.Answer.Yes, "LLM answer stands");
            require(c.reason == (k == 0 ? EventOracle.Reason.NoPanelAgreement : EventOracle.Reason.InsufficientReveals), "reason");
            require(claim(TRADER1, id) == 4 ether, "Yes side paid the whole pool");
            vm.expectRevert(bytes("Nothing to claim"));
            vm.prank(TRADER2);
            market.claim(id);
            require(address(market).balance == 0, "balance");
        }
    }

    /// Both panels abstain (at least 4 Unresolved each) on a disputed Yes: the case certifies
    /// Unresolved, every trader is refunded and the disputer gets its bond back.
    function testUnanimousUnresolvedRefundsTradersAndBond() public {
        uint256 id = createCase();
        buy(TRADER1, id, EventOracle.Answer.Yes, 3 ether);
        buy(TRADER2, id, EventOracle.Answer.No, 1 ether);
        toCutoff(id);
        propose(id, EventOracle.Answer.Yes, 90);
        openDispute(id, TRADER2);
        drawJury(id);
        runVotes(id, [A, A, A, A, Y, A, A, A, A, A]);
        oracle.finalize(id);
        EventOracle.Case memory c = oracle.getCase(id);
        require(c.outcome == EventOracle.Answer.Unresolved && c.reason == EventOracle.Reason.PanelAgreement, "unresolved");
        require(claim(TRADER1, id) == 3 ether && claim(TRADER2, id) == 1 ether, "refunds");
        uint256 before = TRADER2.balance;
        vm.prank(TRADER2);
        oracle.claimBond(id);
        require(TRADER2.balance - before == BOND, "bond refunded");
    }

    function testRefundOnNoProposal() public {
        uint256 id = createCase();
        buy(TRADER1, id, EventOracle.Answer.Yes, 1 ether);
        vm.warp(oracle.getCase(id).proposalEnd);
        oracle.finalize(id);
        require(claim(TRADER1, id) == 1 ether, "refund");
    }

    function testRefundWhenNobodyBackedTheOutcome() public {
        uint256 id = createCase();
        buy(TRADER1, id, EventOracle.Answer.No, 2 ether);
        buy(TRADER2, id, EventOracle.Answer.No, 1 ether);
        settleUnchallenged(id, EventOracle.Answer.Yes);
        require(claim(TRADER1, id) == 2 ether, "refund 1");
        require(claim(TRADER2, id) == 1 ether, "refund 2");
    }

    function testDoubleClaimReverts() public {
        uint256 id = createCase();
        buy(TRADER1, id, EventOracle.Answer.Yes, 1 ether);
        buy(TRADER2, id, EventOracle.Answer.No, 1 ether);
        settleUnchallenged(id, EventOracle.Answer.Yes);
        require(claim(TRADER1, id) == 2 ether, "payout");
        (uint256 yes, uint256 no) = market.positionOf(id, TRADER1);
        require(yes == 0 && no == 0, "stakes zeroed");
        vm.expectRevert(bytes("Nothing to claim"));
        vm.prank(TRADER1);
        market.claim(id);
    }

    function testReentrantClaimCannotDrain() public {
        uint256 id = createCase();
        ReentrantTrader attacker = new ReentrantTrader(market);
        attacker.buy{value: 1 ether}(id, EventOracle.Answer.Yes);
        buy(TRADER1, id, EventOracle.Answer.Yes, 1 ether);
        buy(TRADER2, id, EventOracle.Answer.No, 2 ether);
        settleUnchallenged(id, EventOracle.Answer.Yes);
        attacker.claim();
        require(attacker.reentryBlocked(), "reentry not blocked");
        require(attacker.received() == 2 ether, "attacker paid once");
        require(claim(TRADER1, id) == 2 ether, "honest trader still paid");
        require(address(market).balance == 0, "balance");
    }

    /// Payouts never exceed the pool, and rounding dust is under one wei per winner.
    function testFuzzPayoutsNeverExceedPool(uint96 a, uint96 b, uint96 c) public {
        a = a % 1e24 + 1;
        b = b % 1e24 + 1;
        c = c % 1e24 + 1;
        uint256 id = createCase();
        buy(TRADER1, id, EventOracle.Answer.Yes, a);
        buy(TRADER2, id, EventOracle.Answer.Yes, b);
        buy(WHALE, id, EventOracle.Answer.No, c);
        settleUnchallenged(id, EventOracle.Answer.Yes);
        uint256 paid = claim(TRADER1, id) + claim(TRADER2, id);
        uint256 total = uint256(a) + b + c;
        require(paid <= total && total - paid < 2, "pro rata");
        require(address(market).balance == total - paid, "dust");
    }
}
