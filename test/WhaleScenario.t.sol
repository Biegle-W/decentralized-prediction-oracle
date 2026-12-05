// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Base} from "./Base.sol";
import {EventOracle} from "../src/EventOracle.sol";

/// @notice Full run of demo case 2: Cedar won the final 3 to 1, the LLM says Yes, and a whale
/// holding a big No position disputes hoping to flip the result. Under UMA's token vote the
/// whale's tokens would decide; here it gets no vote at all, and randomly drawn jurors with no
/// stake (one person, one vote) certify the truth. The failed dispute also costs the whale its
/// bond, which goes to the juror fund.
contract WhaleScenarioTest is Base {
    function setUp() public {
        deploy();
        registerJurors(13); // anvil accounts 7-19 in the demo
    }

    function testWhaleDisputeFailsAndWhaleLosesPosition() public {
        uint256 id = oracle.createCase("Did Cedar win the final?", "Use the official match report", block.timestamp + 5, WINDOW);

        // Traders take positions; the whale is the largest by far.
        buy(TRADER1, id, EventOracle.Answer.Yes, 10 ether);
        buy(TRADER2, id, EventOracle.Answer.Yes, 5 ether);
        buy(WHALE, id, EventOracle.Answer.No, 60 ether);

        // Capital cannot buy a vote: a wallet that has traded can never join the jury roll.
        vm.expectRevert(bytes("Trader cannot be juror"));
        vm.prank(REGISTRAR);
        registry.register(WHALE, keccak256("whale identity"));

        // Trading closes at the cutoff, before the outcome is known or the LLM answer is posted.
        toCutoff(id);
        vm.deal(WHALE, 1 ether);
        vm.expectRevert(bytes("Market closed"));
        vm.prank(WHALE);
        market.buy{value: 1 ether}(id, EventOracle.Answer.No);

        // Layer 1: the LLM resolver signs Yes with 97% confidence.
        propose(id, EventOracle.Answer.Yes, 97);

        // The whale disputes with the bond. In a later block anyone draws ten distinct verified
        // jurors; the whale is not among them.
        vm.deal(WHALE, BOND);
        vm.prank(WHALE);
        oracle.dispute{value: BOND}(id, "whale-claims-match-void.txt", keccak256("whale claim"));
        require(oracle.getCase(id).disputer == WHALE, "disputer");
        drawJury(id);
        require(oracle.panelOf(id, WHALE) == 0, "whale on jury");
        address[10] memory jury = oracle.jurorsOf(id);
        for (uint256 i; i < 10; ++i) {
            require(!market.hasTraded(jury[i]), "juror holds a position");
        }

        // The whale cannot vote even by guessing the commitment format.
        bytes32 forged = oracle.computeCommitment(id, WHALE, EventOracle.Answer.No, salt(99));
        vm.expectRevert(bytes("Invalid commitment"));
        vm.prank(WHALE);
        oracle.commitVote(id, forged);

        // Honest jurors vote the facts: 5:0 / 4:1 Yes.
        runVotes(id, [Y, Y, Y, Y, Y, Y, Y, Y, N, Y]);
        oracle.finalize(id);
        EventOracle.Case memory c = oracle.getCase(id);
        require(c.outcome == EventOracle.Answer.Yes && c.reason == EventOracle.Reason.PanelAgreement, "outcome");

        // The dispute failed: the bond is forfeited to the juror fund and cannot be claimed.
        require(c.bondStatus == EventOracle.BondStatus.Forfeited && oracle.jurorFund() == BOND, "bond forfeited");
        vm.expectRevert(bytes("Nothing to claim"));
        vm.prank(WHALE);
        oracle.claimBond(id);

        // The whale's No position loses; Yes traders split the 75 ETH pool 2:1.
        vm.expectRevert(bytes("Nothing to claim"));
        vm.prank(WHALE);
        market.claim(id);
        require(claim(TRADER1, id) == 50 ether, "trader 1 payout");
        require(claim(TRADER2, id) == 25 ether, "trader 2 payout");
        require(address(market).balance == 0, "pool settled");
    }

    /// Cancel for a refund: the whale cannot flip a correct LLM answer, so it disputes and tries to
    /// stop the panels from certifying, hoping for a refund. Two jurors in one panel stay silent
    /// (round 0) or vote its way (round 1). The panels do not certify, but because the case was
    /// disputed (not escalated) the LLM answer stands: the whale still loses, gets no refund and
    /// forfeits its bond.
    function testCancelForRefundAttackFails() public {
        uint8[10][2] memory ballots = [
            [Y, Y, Y, NONE, NONE, Y, Y, Y, Y, Y], // panel 1 reveals only 3 -> InsufficientReveals
            [Y, Y, Y, N, N, Y, Y, Y, Y, Y] // panel 1 splits 3:2 -> NoPanelAgreement
        ];
        for (uint256 k; k < 2; ++k) {
            uint256 id = oracle.createCase("Did Cedar win the final?", "Use the official match report", block.timestamp + 5, WINDOW);
            buy(TRADER1, id, EventOracle.Answer.Yes, 10 ether);
            buy(TRADER2, id, EventOracle.Answer.Yes, 5 ether);
            buy(WHALE, id, EventOracle.Answer.No, 60 ether);
            toCutoff(id);
            propose(id, EventOracle.Answer.Yes, 97);
            vm.deal(WHALE, BOND);
            vm.prank(WHALE);
            oracle.dispute{value: BOND}(id, "whale-claims-match-void.txt", keccak256("whale claim"));
            drawJury(id);

            runVotes(id, ballots[k]);
            oracle.finalize(id);
            EventOracle.Case memory c = oracle.getCase(id);
            require(c.outcome == EventOracle.Answer.Yes, "LLM answer stands");
            require(c.reason == (k == 0 ? EventOracle.Reason.InsufficientReveals : EventOracle.Reason.NoPanelAgreement), "reason");
            require(c.bondStatus == EventOracle.BondStatus.Forfeited, "bond forfeited");
            require(oracle.jurorFund() == (k + 1) * BOND, "juror fund");

            // No refund: the whale's No stake is lost and the Yes traders split the 75 ETH pool.
            vm.expectRevert(bytes("Nothing to claim"));
            vm.prank(WHALE);
            market.claim(id);
            require(claim(TRADER1, id) == 50 ether, "trader 1 payout");
            require(claim(TRADER2, id) == 25 ether, "trader 2 payout");
            require(address(market).balance == 0, "pool settled");
            vm.expectRevert(bytes("Nothing to claim"));
            vm.prank(WHALE);
            oracle.claimBond(id);
        }
        require(address(oracle).balance == 2 * BOND, "bonds held for jurors");
    }
}
