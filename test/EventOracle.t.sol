// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Base} from "./Base.sol";
import {EventOracle} from "../src/EventOracle.sol";

/// @dev A disputer that refuses incoming payments, used to test a failed bond refund.
contract RejectingDisputer {
    function dispute(EventOracle oracle, uint256 id) external payable {
        oracle.dispute{value: msg.value}(id, "counter-evidence.txt", keccak256("counter"));
    }

    function claimBond(EventOracle oracle, uint256 id) external {
        oracle.claimBond(id);
    }
}

/// @dev A disputer that tries to claim its bond a second time while the first payment arrives.
contract ReentrantDisputer {
    EventOracle private immutable oracle;
    uint256 private caseId;
    bool public reentryBlocked;
    uint256 public received;

    constructor(EventOracle oracle_) {
        oracle = oracle_;
    }

    function dispute(uint256 id) external payable {
        caseId = id;
        oracle.dispute{value: msg.value}(id, "counter-evidence.txt", keccak256("counter"));
    }

    function claimBond() external {
        oracle.claimBond(caseId);
    }

    receive() external payable {
        received += msg.value;
        if (received == msg.value) {
            try oracle.claimBond(caseId) {} catch Error(string memory reason) {
                reentryBlocked = keccak256(bytes(reason)) == keccak256("Nothing to claim");
            }
        }
    }
}

contract EventOracleTest is Base {
    /// @dev secp256k1 curve order, used to build the "twin" signature with a large s.
    uint256 private constant CURVE_ORDER = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141;

    function setUp() public {
        deploy();
        registerJurors(13);
    }

    function assertOutcome(uint256 id, EventOracle.Answer outcome, EventOracle.Reason reason) private view {
        EventOracle.Case memory c = oracle.getCase(id);
        require(c.finalized, "not finalized");
        require(c.outcome == outcome, "outcome");
        require(c.reason == reason, "reason");
    }

    /// @dev Signs a Yes proposal with `key` and relays it from `relayer`. A nonempty
    /// `expectedRevert` makes the proposal call itself expect that revert (signing first, because
    /// signing also calls the oracle).
    function proposeSigned(
        address relayer,
        uint256 key,
        uint256 id,
        uint8 confidence,
        bytes32 digest,
        bytes32 attestation,
        string memory expectedRevert
    ) private {
        bytes memory sig = signProposal(key, id, EventOracle.Answer.Yes, confidence, digest, attestation, MODEL, REPORT);
        if (bytes(expectedRevert).length != 0) vm.expectRevert(bytes(expectedRevert));
        vm.prank(relayer);
        oracle.proposeLLM(id, EventOracle.Answer.Yes, confidence, digest, attestation, MODEL, REPORT, sig);
    }

    /// @dev Case at the cutoff, ready for a proposal.
    function caseAtCutoff() private returns (uint256 id) {
        id = createCase();
        toCutoff(id);
    }

    /// @dev A fresh deployment whose case 1 is disputed at block 100, so its draw is booked on
    /// block 101. Two calls give two identical setups, which lets a test compare two draws.
    function freshPendingDraw() private returns (uint256 id) {
        deploy();
        registerJurors(13);
        id = caseAtCutoff();
        propose(id, EventOracle.Answer.Yes, 90);
        openDispute(id, DISPUTER);
    }

    // ---- Case creation and Layer 1 (LLM proposal) ----

    function testWiring() public view {
        require(address(oracle.registry()) == address(registry) && oracle.resolver() == RESOLVER, "oracle");
        require(address(market.oracle()) == address(oracle) && address(market.registry()) == address(registry), "market");
        require(registry.market() == address(market) && registry.registrar() == REGISTRAR, "registry");
        require(registry.resolver() == RESOLVER && oracle.DISPUTE_BOND() == BOND, "roles and bond");
    }

    function testCreateCaseValidation() public {
        vm.expectRevert(bytes("Missing rules"));
        oracle.createCase("", "rules", block.timestamp, WINDOW);
        vm.expectRevert(bytes("Invalid timing"));
        oracle.createCase("q", "rules", block.timestamp, 0);
        vm.expectRevert(bytes("Invalid timing"));
        oracle.createCase("q", "rules", block.timestamp, 7 days + 1);
        vm.expectRevert(bytes("Invalid timing"));
        oracle.createCase("q", "rules", block.timestamp + 366 days, WINDOW);
        vm.expectRevert(bytes("Proposal expired"));
        oracle.createCase("q", "rules", block.timestamp - WINDOW, WINDOW);
        vm.expectRevert(bytes("Unknown case"));
        oracle.phase(1);
        uint256 id = createCase();
        require(id == 1 && oracle.caseCount() == 1, "id");
        require(oracle.phase(id) == EventOracle.Phase.BeforeCutoff, "phase");
        require(oracle.getCase(id).proposalEnd == block.timestamp + 5 + WINDOW, "proposalEnd");
    }

    function testProposalValidation() public {
        uint256 id = createCase();
        proposeSigned(RESOLVER, RESOLVER_KEY, id, 95, DIGEST, ATTESTATION, "Wrong phase"); // before the cutoff
        toCutoff(id);
        proposeSigned(RESOLVER, RESOLVER_KEY, id, 101, DIGEST, ATTESTATION, "Invalid proposal");
        proposeSigned(RESOLVER, RESOLVER_KEY, id, 95, bytes32(0), ATTESTATION, "Invalid proposal");
        proposeSigned(RESOLVER, RESOLVER_KEY, id, 95, DIGEST, bytes32(0), "Invalid proposal");

        bytes memory noModel = signProposal(RESOLVER_KEY, id, EventOracle.Answer.Yes, 95, DIGEST, ATTESTATION, "", REPORT);
        vm.expectRevert(bytes("Invalid proposal"));
        oracle.proposeLLM(id, EventOracle.Answer.Yes, 95, DIGEST, ATTESTATION, "", REPORT, noModel);
        bytes memory noReport = signProposal(RESOLVER_KEY, id, EventOracle.Answer.Yes, 95, DIGEST, ATTESTATION, MODEL, "");
        vm.expectRevert(bytes("Invalid proposal"));
        oracle.proposeLLM(id, EventOracle.Answer.Yes, 95, DIGEST, ATTESTATION, MODEL, "", noReport);

        proposeSigned(RESOLVER, RESOLVER_KEY, id, 100, DIGEST, ATTESTATION, "");
        proposeSigned(RESOLVER, RESOLVER_KEY, id, 95, DIGEST, ATTESTATION, "Wrong phase"); // only one proposal per case
    }

    /// A Yes or No below 70% confidence cannot stand unchallenged: it must be sent as Unresolved.
    function testLowConfidenceMustEscalate() public {
        uint256 id = caseAtCutoff();
        proposeSigned(RESOLVER, RESOLVER_KEY, id, 69, DIGEST, ATTESTATION, "Low confidence must escalate");
        bytes memory no69 = signProposal(RESOLVER_KEY, id, EventOracle.Answer.No, 69, DIGEST, ATTESTATION, MODEL, REPORT);
        vm.expectRevert(bytes("Low confidence must escalate"));
        oracle.proposeLLM(id, EventOracle.Answer.No, 69, DIGEST, ATTESTATION, MODEL, REPORT, no69);

        propose(id, EventOracle.Answer.Unresolved, 69); // the same doubt, sent as Unresolved
        require(oracle.getCase(id).escalated, "escalated");

        uint256 edge = caseAtCutoff();
        propose(edge, EventOracle.Answer.Yes, 70); // 70 is enough
        require(oracle.phase(edge) == EventOracle.Phase.Challenge, "70 accepted");
    }

    function testProposalStoresAttestationAndSigner() public {
        uint256 id = caseAtCutoff();
        propose(id, EventOracle.Answer.Yes, 95);
        EventOracle.Case memory c = oracle.getCase(id);
        require(c.llm.answer == EventOracle.Answer.Yes && c.llm.confidence == 95, "answer");
        require(c.llm.evidenceDigest == DIGEST && c.llm.attestation == ATTESTATION, "hashes");
        require(keccak256(bytes(c.llm.modelId)) == keccak256(bytes(MODEL)), "model");
        require(keccak256(bytes(c.llm.reportURI)) == keccak256(bytes(REPORT)), "report");
        require(c.llm.signer == RESOLVER, "signer");
        require(c.challengeEnd == block.timestamp + WINDOW && !c.escalated, "window");
        require(oracle.phase(id) == EventOracle.Phase.Challenge, "phase");
    }

    // ---- Signed proposals ----

    /// The digest matches the standard signed message formula, written out here by hand.
    function testProposalDigestFormula() public view {
        bytes32 domain = keccak256(
            abi.encode(
                keccak256("EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"),
                keccak256("EventOracle"),
                keccak256("1"),
                block.chainid,
                address(oracle)
            )
        );
        bytes32 structHash = keccak256(
            abi.encode(
                keccak256(
                    "LLMProposal(uint256 caseId,uint8 answer,uint8 confidence,bytes32 evidenceDigest,bytes32 attestation,bytes32 modelIdHash,bytes32 reportURIHash)"
                ),
                uint256(7),
                uint8(EventOracle.Answer.No),
                uint8(88),
                DIGEST,
                ATTESTATION,
                keccak256(bytes(MODEL)),
                keccak256(bytes(REPORT))
            )
        );
        bytes32 expected = keccak256(abi.encodePacked("\x19\x01", domain, structHash));
        require(oracle.domainSeparator() == domain, "domain");
        require(
            oracle.proposalDigest(7, EventOracle.Answer.No, 88, DIGEST, ATTESTATION, MODEL, REPORT) == expected, "digest"
        );
    }

    /// Anyone may relay the resolver's signed proposal; the stored signer is still the resolver.
    function testThirdPartyCanRelaySignedProposal() public {
        uint256 id = caseAtCutoff();
        proposeSigned(TRADER1, RESOLVER_KEY, id, 95, DIGEST, ATTESTATION, "");
        EventOracle.Case memory c = oracle.getCase(id);
        require(c.proposed && c.llm.signer == RESOLVER, "relayed");
    }

    /// v may be given as 0 or 1 instead of 27 or 28.
    function testSignatureWithZeroOrOneVIsAccepted() public {
        uint256 id = caseAtCutoff();
        bytes32 digest = oracle.proposalDigest(id, EventOracle.Answer.Yes, 95, DIGEST, ATTESTATION, MODEL, REPORT);
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(RESOLVER_KEY, digest);
        oracle.proposeLLM(id, EventOracle.Answer.Yes, 95, DIGEST, ATTESTATION, MODEL, REPORT, abi.encodePacked(r, s, v - 27));
        require(oracle.getCase(id).llm.signer == RESOLVER, "signer");
    }

    function testWrongSignerReverts() public {
        uint256 id = caseAtCutoff();
        uint256 otherKey = uint256(keccak256("someone else"));
        proposeSigned(RESOLVER, otherKey, id, 95, DIGEST, ATTESTATION, "Bad resolver signature");
        require(!oracle.getCase(id).proposed, "not proposed");
    }

    /// Changing any signed field after signing breaks the signature.
    function testTamperedFieldReverts() public {
        uint256 id = caseAtCutoff();
        bytes memory sig = signProposal(RESOLVER_KEY, id, EventOracle.Answer.Yes, 95, DIGEST, ATTESTATION, MODEL, REPORT);
        vm.expectRevert(bytes("Bad resolver signature"));
        oracle.proposeLLM(id, EventOracle.Answer.No, 95, DIGEST, ATTESTATION, MODEL, REPORT, sig); // answer
        vm.expectRevert(bytes("Bad resolver signature"));
        oracle.proposeLLM(id, EventOracle.Answer.Yes, 96, DIGEST, ATTESTATION, MODEL, REPORT, sig); // confidence
        vm.expectRevert(bytes("Bad resolver signature"));
        oracle.proposeLLM(id, EventOracle.Answer.Yes, 95, keccak256("other"), ATTESTATION, MODEL, REPORT, sig);
        vm.expectRevert(bytes("Bad resolver signature"));
        oracle.proposeLLM(id, EventOracle.Answer.Yes, 95, DIGEST, ATTESTATION, "other-model", REPORT, sig);
        vm.expectRevert(bytes("Bad resolver signature"));
        oracle.proposeLLM(id, EventOracle.Answer.Yes, 95, DIGEST, ATTESTATION, MODEL, "other.json", sig);

        // A signature for one case cannot be used on another case.
        uint256 other = caseAtCutoff();
        vm.expectRevert(bytes("Bad resolver signature"));
        oracle.proposeLLM(other, EventOracle.Answer.Yes, 95, DIGEST, ATTESTATION, MODEL, REPORT, sig);

        // Wrong length.
        vm.expectRevert(bytes("Bad resolver signature"));
        oracle.proposeLLM(id, EventOracle.Answer.Yes, 95, DIGEST, ATTESTATION, MODEL, REPORT, bytes("short"));

        oracle.proposeLLM(id, EventOracle.Answer.Yes, 95, DIGEST, ATTESTATION, MODEL, REPORT, sig); // untouched: works
    }

    /// Every signature has a twin with s' = order - s that recovers the same signer. The contract
    /// accepts only the small s form.
    function testHighSTwinSignatureReverts() public {
        uint256 id = caseAtCutoff();
        bytes32 digest = oracle.proposalDigest(id, EventOracle.Answer.Yes, 95, DIGEST, ATTESTATION, MODEL, REPORT);
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(RESOLVER_KEY, digest);
        bytes32 highS = bytes32(CURVE_ORDER - uint256(s));
        uint8 flippedV = v == 27 ? 28 : 27;
        require(ecrecover(digest, flippedV, r, highS) == RESOLVER, "twin recovers the resolver");
        vm.expectRevert(bytes("Bad resolver signature"));
        oracle.proposeLLM(id, EventOracle.Answer.Yes, 95, DIGEST, ATTESTATION, MODEL, REPORT, abi.encodePacked(r, highS, flippedV));
    }

    function testUnchallengedLLMAnswerStands() public {
        uint256 id = caseAtCutoff();
        propose(id, EventOracle.Answer.Yes, 95);
        vm.expectRevert(bytes("Wrong phase"));
        oracle.finalize(id); // still in the challenge window
        vm.warp(oracle.getCase(id).challengeEnd);
        require(oracle.phase(id) == EventOracle.Phase.Ready, "ready");
        oracle.finalize(id);
        assertOutcome(id, EventOracle.Answer.Yes, EventOracle.Reason.LLMUnchallenged);
        require(oracle.jurorsOf(id)[0] == address(0), "no jury");
        require(oracle.getCase(id).bondStatus == EventOracle.BondStatus.None, "no bond");
    }

    function testNoProposalFinalizesUnresolved() public {
        uint256 id = createCase();
        vm.warp(oracle.getCase(id).proposalEnd);
        oracle.finalize(id);
        assertOutcome(id, EventOracle.Answer.Unresolved, EventOracle.Reason.NoProposal);
    }

    // ---- Escalation and the jury draw ----

    function testEscalationBooksDrawThenDraws() public {
        uint256 id = caseAtCutoff();
        propose(id, EventOracle.Answer.Unresolved, 58);
        EventOracle.Case memory c = oracle.getCase(id);
        require(c.escalated && c.disputer == address(0), "escalated");
        require(c.drawBlock == block.number + 1 && !c.juryDrawn, "draw booked");
        require(oracle.phase(id) == EventOracle.Phase.Commit, "commit phase while pending");
        require(oracle.jurorsOf(id)[0] == address(0), "nobody drawn yet");
        vm.deal(address(this), BOND);
        vm.expectRevert(bytes("Wrong phase"));
        oracle.dispute{value: BOND}(id, "x", keccak256("x")); // no challenge window after escalation

        drawJury(id);
        c = oracle.getCase(id);
        require(c.juryDrawn, "drawn");
        require(c.commitEnd == block.timestamp + WINDOW && c.revealEnd == c.commitEnd + WINDOW, "windows");
        assertValidJury(id);
        require(c.bondStatus == EventOracle.BondStatus.None, "no bond on escalation");
    }

    function testEscalatedCaseDecidedByPanels() public {
        uint256 id = escalatedCase(58);
        runVotes(id, [N, N, N, N, Y, N, N, N, N, N]); // 4:1 / 5:0 No
        oracle.finalize(id);
        assertOutcome(id, EventOracle.Answer.No, EventOracle.Reason.PanelAgreement);
        require(oracle.jurorFund() == 0, "no bond");
    }

    function testDisputeDrawsTenDistinctRegisteredJurors() public {
        uint256 id = disputedCase(EventOracle.Answer.Yes, DISPUTER);
        EventOracle.Case memory c = oracle.getCase(id);
        require(c.disputer == DISPUTER && c.disputeHash == keccak256("counter"), "dispute");
        require(keccak256(bytes(c.disputeSource)) == keccak256("counter-evidence.txt"), "source");
        require(c.bond == BOND && c.bondStatus == EventOracle.BondStatus.Pending, "bond");
        require(address(oracle).balance == BOND, "bond held");
        require(c.commitEnd == block.timestamp + WINDOW && c.revealEnd == c.commitEnd + WINDOW, "windows");
        require(oracle.phase(id) == EventOracle.Phase.Commit, "phase");
        assertValidJury(id);
    }

    function testCommitBeforeDrawReverts() public {
        uint256 id = caseAtCutoff();
        propose(id, EventOracle.Answer.Yes, 90);
        openDispute(id, DISPUTER);
        require(oracle.phase(id) == EventOracle.Phase.Commit, "commit phase");
        vm.expectRevert(bytes("Jury not drawn"));
        vm.prank(jurorWallet(0));
        oracle.commitVote(id, keccak256("vote"));
        vm.expectRevert(bytes("Wrong phase"));
        oracle.finalize(id); // the draw is still pending
    }

    /// If nobody draws the jury before the draw deadline, the case does not wait forever: it
    /// settles with no votes, so a disputed case keeps the LLM answer and the bond is forfeited.
    function testMissedDrawDeadlineKeepsLLMAnswer() public {
        uint256 id = caseAtCutoff();
        propose(id, EventOracle.Answer.Yes, 90);
        openDispute(id, DISPUTER);
        uint256 deadline = oracle.drawDeadline(id);
        require(deadline == block.timestamp + WINDOW, "deadline one window later");
        vm.warp(deadline - 1);
        require(oracle.phase(id) == EventOracle.Phase.Commit, "still waiting for the draw");
        vm.warp(deadline);
        require(oracle.phase(id) == EventOracle.Phase.Ready, "ready after the deadline");
        vm.roll(oracle.getCase(id).drawBlock + 1);
        vm.expectRevert(bytes("Draw deadline passed"));
        oracle.drawJury(id);
        oracle.finalize(id);
        assertOutcome(id, EventOracle.Answer.Yes, EventOracle.Reason.InsufficientReveals);
        EventOracle.Case memory c = oracle.getCase(id);
        require(c.bondStatus == EventOracle.BondStatus.Forfeited && oracle.jurorFund() == BOND, "bond forfeited");
    }

    /// An escalated case whose jury is never drawn ends Unresolved, so every stake is refunded.
    function testMissedDrawDeadlineEscalatedIsUnresolved() public {
        uint256 id = caseAtCutoff();
        propose(id, EventOracle.Answer.Unresolved, 40);
        vm.warp(oracle.drawDeadline(id));
        oracle.finalize(id);
        assertOutcome(id, EventOracle.Answer.Unresolved, EventOracle.Reason.InsufficientReveals);
    }

    /// Rebooking a late draw keeps the original deadline, so rebooking cannot stretch the wait.
    function testRebookKeepsDrawDeadline() public {
        uint256 id = caseAtCutoff();
        propose(id, EventOracle.Answer.Yes, 90);
        openDispute(id, DISPUTER);
        uint256 deadline = oracle.drawDeadline(id);
        vm.roll(oracle.getCase(id).drawBlock + 257);
        vm.warp(block.timestamp + 1);
        oracle.drawJury(id); // too late for the block hash: booked again
        require(!oracle.getCase(id).juryDrawn && oracle.drawDeadline(id) == deadline, "same deadline");
    }

    function testDrawBeforeDrawBlockReverts() public {
        uint256 id = caseAtCutoff();
        propose(id, EventOracle.Answer.Yes, 90);
        openDispute(id, DISPUTER);
        uint256 drawBlock = oracle.getCase(id).drawBlock;
        require(drawBlock == block.number + 1, "next block");
        vm.expectRevert(bytes("Draw block not reached"));
        oracle.drawJury(id); // same block as the dispute
        vm.roll(drawBlock);
        vm.expectRevert(bytes("Draw block not reached"));
        oracle.drawJury(id); // the booked block's hash is not known inside that block
        vm.roll(drawBlock + 1);
        oracle.drawJury(id);
        require(oracle.getCase(id).juryDrawn, "drawn");
        vm.expectRevert(bytes("Jury already drawn"));
        oracle.drawJury(id);
    }

    function testDrawNeedsDisputeOrEscalation() public {
        vm.expectRevert(bytes("Unknown case"));
        oracle.drawJury(1);
        uint256 id = caseAtCutoff();
        vm.expectRevert(bytes("Wrong phase"));
        oracle.drawJury(id); // nothing proposed
        propose(id, EventOracle.Answer.Yes, 90);
        vm.roll(block.number + 5);
        vm.expectRevert(bytes("Wrong phase"));
        oracle.drawJury(id); // proposed but not disputed
    }

    /// The chain only keeps the last 256 block hashes. A late draw books a new block instead,
    /// and a draw after that block works.
    function testLateDrawRebooksThenWorks() public {
        uint256 id = caseAtCutoff();
        propose(id, EventOracle.Answer.Yes, 90);
        openDispute(id, DISPUTER);
        uint256 first = oracle.getCase(id).drawBlock;
        vm.roll(first + 257);
        vm.expectEmit(address(oracle));
        emit EventOracle.JuryDrawPending(id, first + 258); // the draw is booked again
        oracle.drawJury(id);
        EventOracle.Case memory c = oracle.getCase(id);
        require(!c.juryDrawn && c.drawBlock == block.number + 1, "rebooked");
        require(oracle.jurorsOf(id)[0] == address(0), "nobody drawn");
        vm.expectRevert(bytes("Draw block not reached"));
        oracle.drawJury(id);
        vm.roll(c.drawBlock + 1);
        oracle.drawJury(id);
        require(oracle.getCase(id).juryDrawn, "drawn");
        assertValidJury(id);
    }

    /// The chain still remembers the booked block 256 blocks later, so the draw works then.
    function testDrawAtLastRememberedBlockWorks() public {
        uint256 id = caseAtCutoff();
        propose(id, EventOracle.Answer.Yes, 90);
        openDispute(id, DISPUTER);
        uint256 first = oracle.getCase(id).drawBlock;
        vm.roll(first + 256);
        oracle.drawJury(id);
        EventOracle.Case memory c = oracle.getCase(id);
        require(c.juryDrawn && c.drawBlock == first, "drawn from the booked block");
        assertValidJury(id);
    }

    /// Two identical setups drawn by different callers get the same jury: the caller has no effect.
    function testDrawDoesNotDependOnCaller() public {
        uint256 id = freshPendingDraw();
        vm.roll(oracle.getCase(id).drawBlock + 1);
        vm.setBlockhash(oracle.getCase(id).drawBlock, keccak256("block 101"));
        vm.prank(TRADER1);
        oracle.drawJury(id);
        bytes32 byTrader = keccak256(abi.encode(oracle.jurorsOf(id)));

        id = freshPendingDraw();
        vm.roll(oracle.getCase(id).drawBlock + 1);
        vm.setBlockhash(oracle.getCase(id).drawBlock, keccak256("block 101"));
        vm.prank(WHALE);
        oracle.drawJury(id);
        require(keccak256(abi.encode(oracle.jurorsOf(id))) == byTrader, "caller changed the jury");
    }

    /// Different block hashes give different juries (the draw is not a fixed roster).
    function testDrawDependsOnBlockHash() public {
        bytes32 first;
        bool differs;
        for (uint256 r; r < 5; ++r) {
            uint256 id = freshPendingDraw();
            vm.roll(oracle.getCase(id).drawBlock + 1);
            vm.setBlockhash(oracle.getCase(id).drawBlock, keccak256(abi.encode("block", r)));
            oracle.drawJury(id);
            bytes32 jury = keccak256(abi.encode(oracle.jurorsOf(id)));
            if (r == 0) first = jury;
            else if (jury != first) differs = true;
        }
        require(differs, "draw never changed");
    }

    function testDrawWithExactlyTenJurorsUsesEveryone() public {
        deploy();
        registerJurors(10);
        uint256 id = disputedCase(EventOracle.Answer.Yes, DISPUTER);
        assertValidJury(id);
        for (uint256 i; i < 10; ++i) require(oracle.panelOf(id, jurorWallet(i)) != 0, "juror missing");
    }

    function testFuzzDrawIsDistinctAndBalanced(bytes32 randomness, uint8 extra) public {
        if (randomness == 0) randomness = keccak256("nonzero");
        deploy();
        registerJurors(10 + uint256(extra) % 30);
        uint256 id = caseAtCutoff();
        propose(id, EventOracle.Answer.No, 90);
        openDispute(id, DISPUTER);
        vm.roll(oracle.getCase(id).drawBlock + 1);
        vm.setBlockhash(oracle.getCase(id).drawBlock, randomness);
        oracle.drawJury(id);
        assertValidJury(id);
    }

    /// With fewer than 10 jurors no answer could be checked by a jury, so no proposal is accepted
    /// (Yes, No or Unresolved). The case then ends Unresolved with no proposal.
    function testNotEnoughJurorsReverts() public {
        deploy();
        registerJurors(9);
        uint256 id = caseAtCutoff();
        bytes memory yes = signProposal(RESOLVER_KEY, id, EventOracle.Answer.Yes, 90, DIGEST, ATTESTATION, MODEL, REPORT);
        vm.expectRevert(bytes("Not enough jurors"));
        oracle.proposeLLM(id, EventOracle.Answer.Yes, 90, DIGEST, ATTESTATION, MODEL, REPORT, yes);
        vm.warp(oracle.getCase(id).proposalEnd);
        oracle.finalize(id);
        assertOutcome(id, EventOracle.Answer.Unresolved, EventOracle.Reason.NoProposal);

        uint256 escalated = caseAtCutoff();
        bytes memory sig =
            signProposal(RESOLVER_KEY, escalated, EventOracle.Answer.Unresolved, 40, DIGEST, ATTESTATION, MODEL, REPORT);
        vm.expectRevert(bytes("Not enough jurors"));
        oracle.proposeLLM(escalated, EventOracle.Answer.Unresolved, 40, DIGEST, ATTESTATION, MODEL, REPORT, sig);
    }

    // ---- Disputes and the bond ----

    function testResolverCannotDispute() public {
        uint256 id = caseAtCutoff();
        propose(id, EventOracle.Answer.Yes, 90);
        vm.deal(RESOLVER, BOND);
        vm.expectRevert(bytes("Resolver cannot dispute"));
        vm.prank(RESOLVER);
        oracle.dispute{value: BOND}(id, "counter", keccak256("counter"));
    }

    function testVerifierCannotDispute() public {
        uint256 id = caseAtCutoff();
        propose(id, EventOracle.Answer.Yes, 90);
        vm.deal(REGISTRAR, BOND);
        vm.expectRevert(bytes("Verifier cannot dispute"));
        vm.prank(REGISTRAR);
        oracle.dispute{value: BOND}(id, "counter", keccak256("counter"));
    }

    function testJurorCannotDispute() public {
        uint256 id = caseAtCutoff();
        propose(id, EventOracle.Answer.Yes, 90);
        address juror = jurorWallet(3);
        vm.deal(juror, BOND);
        vm.expectRevert(bytes("Jurors cannot dispute"));
        vm.prank(juror);
        oracle.dispute{value: BOND}(id, "counter", keccak256("counter"));
    }

    function testDisputeRequiresExactBond() public {
        uint256 id = caseAtCutoff();
        propose(id, EventOracle.Answer.Yes, 90);
        vm.deal(DISPUTER, 1 ether);
        vm.expectRevert(bytes("Bond required"));
        vm.prank(DISPUTER);
        oracle.dispute(id, "counter", keccak256("counter"));
        vm.expectRevert(bytes("Bond required"));
        vm.prank(DISPUTER);
        oracle.dispute{value: BOND - 1}(id, "counter", keccak256("counter"));
        vm.expectRevert(bytes("Bond required"));
        vm.prank(DISPUTER);
        oracle.dispute{value: 2 * BOND}(id, "counter", keccak256("counter"));
        vm.prank(DISPUTER);
        oracle.dispute{value: BOND}(id, "counter", keccak256("counter"));
        require(oracle.getCase(id).disputer == DISPUTER, "disputed");
    }

    function testDisputeValidationAndTiming() public {
        vm.deal(address(this), 1 ether);
        uint256 id = createCase();
        vm.expectRevert(bytes("Wrong phase"));
        oracle.dispute{value: BOND}(id, "counter", keccak256("counter")); // nothing proposed yet
        toCutoff(id);
        propose(id, EventOracle.Answer.Yes, 90);
        vm.expectRevert(bytes("Invalid dispute"));
        oracle.dispute{value: BOND}(id, "", keccak256("counter"));
        vm.expectRevert(bytes("Invalid dispute"));
        oracle.dispute{value: BOND}(id, "counter", bytes32(0));
        vm.warp(oracle.getCase(id).challengeEnd);
        vm.expectRevert(bytes("Wrong phase"));
        oracle.dispute{value: BOND}(id, "counter", keccak256("counter")); // challenge window closed
    }

    /// A dispute that wins: the bond can be claimed back once, and only by the disputer.
    function testWinningDisputeBondClaimedOnce() public {
        uint256 id = disputedCase(EventOracle.Answer.Yes, DISPUTER);
        vm.expectRevert(bytes("Nothing to claim"));
        vm.prank(DISPUTER);
        oracle.claimBond(id); // not finalized yet
        runVotes(id, [N, N, N, N, Y, N, N, N, N, Y]); // 4:1 / 4:1 No
        oracle.finalize(id);
        assertOutcome(id, EventOracle.Answer.No, EventOracle.Reason.PanelAgreement);
        require(oracle.getCase(id).bondStatus == EventOracle.BondStatus.Refundable, "refundable");

        vm.expectRevert(bytes("Nothing to claim"));
        vm.prank(TRADER1);
        oracle.claimBond(id); // not the disputer
        uint256 before = DISPUTER.balance;
        vm.prank(DISPUTER);
        oracle.claimBond(id);
        require(DISPUTER.balance - before == BOND, "bond returned");
        require(oracle.getCase(id).bondStatus == EventOracle.BondStatus.Claimed, "claimed");
        vm.expectRevert(bytes("Nothing to claim"));
        vm.prank(DISPUTER);
        oracle.claimBond(id); // only once
        require(oracle.jurorFund() == 0 && address(oracle).balance == 0, "nothing kept");
    }

    /// A dispute that fails: the bond goes to the juror fund and cannot be claimed.
    function testLosingDisputeBondGoesToJurorFund() public {
        uint256 id = disputedCase(EventOracle.Answer.Yes, DISPUTER);
        runVotes(id, [Y, Y, Y, Y, Y, Y, Y, N, Y, Y]); // the panels uphold Yes
        oracle.finalize(id);
        assertOutcome(id, EventOracle.Answer.Yes, EventOracle.Reason.PanelAgreement);
        EventOracle.Case memory c = oracle.getCase(id);
        require(c.bondStatus == EventOracle.BondStatus.Forfeited, "forfeited");
        require(oracle.jurorFund() == BOND && address(oracle).balance == BOND, "juror fund");
        vm.expectRevert(bytes("Nothing to claim"));
        vm.prank(DISPUTER);
        oracle.claimBond(id);
    }

    /// A disputer contract that calls claimBond again while being paid gets its bond only once,
    /// and another case's bond held by the oracle stays untouched.
    function testReentrantClaimBondPaysOnce() public {
        uint256 other = caseAtCutoff();
        propose(other, EventOracle.Answer.Yes, 90);
        openDispute(other, DISPUTER); // this bond stays in the oracle until that case ends

        ReentrantDisputer attacker = new ReentrantDisputer(oracle);
        uint256 id = caseAtCutoff();
        propose(id, EventOracle.Answer.Yes, 90);
        vm.deal(address(this), BOND);
        attacker.dispute{value: BOND}(id);
        drawJury(id);
        runVotes(id, [N, N, N, N, N, N, N, N, N, N]); // the dispute wins
        oracle.finalize(id);

        attacker.claimBond();
        require(attacker.reentryBlocked(), "reentry not blocked");
        require(attacker.received() == BOND, "bond paid once");
        require(oracle.getCase(id).bondStatus == EventOracle.BondStatus.Claimed, "claimed");
        require(address(oracle).balance == BOND, "other bond untouched");
    }

    function testBondRefundToContractThatRejectsPaymentReverts() public {
        RejectingDisputer rejecter = new RejectingDisputer();
        uint256 id = caseAtCutoff();
        propose(id, EventOracle.Answer.Yes, 90);
        vm.deal(address(this), BOND);
        rejecter.dispute{value: BOND}(oracle, id);
        drawJury(id);
        runVotes(id, [N, N, N, N, N, N, N, N, N, N]);
        oracle.finalize(id);
        vm.expectRevert(bytes("Transfer failed"));
        rejecter.claimBond(oracle, id);
        require(oracle.getCase(id).bondStatus == EventOracle.BondStatus.Refundable, "still refundable");
    }

    // ---- Layer 2 voting ----

    function testNonDrawnJurorCannotCommit() public {
        uint256 id = disputedCase(EventOracle.Answer.Yes, DISPUTER);
        address outsider;
        for (uint256 i; i < 13; ++i) {
            if (oracle.panelOf(id, jurorWallet(i)) == 0) outsider = jurorWallet(i);
        }
        require(outsider != address(0) && registry.isJuror(outsider), "need registered non-drawn juror");
        bytes32 hash = oracle.computeCommitment(id, outsider, EventOracle.Answer.Yes, salt(0));
        vm.expectRevert(bytes("Invalid commitment"));
        vm.prank(outsider);
        oracle.commitVote(id, hash);
        vm.expectRevert(bytes("Invalid commitment"));
        vm.prank(DISPUTER);
        oracle.commitVote(id, hash);
    }

    function testInvalidVotesRejected() public {
        uint256 id = disputedCase(EventOracle.Answer.Yes, DISPUTER);
        address[10] memory jury = oracle.jurorsOf(id);
        vm.expectRevert(bytes("Invalid commitment"));
        vm.prank(jury[0]);
        oracle.commitVote(id, bytes32(0));
        commit(id, 0, Y);
        bytes32 again = oracle.computeCommitment(id, jury[0], EventOracle.Answer.Yes, salt(0));
        vm.expectRevert(bytes("Already committed"));
        vm.prank(jury[0]);
        oracle.commitVote(id, again);
        vm.expectRevert(bytes("Wrong phase"));
        vm.prank(jury[0]);
        oracle.revealVote(id, EventOracle.Answer.Yes, salt(0)); // still in the commit window
        vm.warp(oracle.getCase(id).commitEnd);
        require(oracle.phase(id) == EventOracle.Phase.Reveal, "reveal phase");
        bytes32 late = oracle.computeCommitment(id, jury[1], EventOracle.Answer.Yes, salt(1));
        vm.expectRevert(bytes("Wrong phase"));
        vm.prank(jury[1]);
        oracle.commitVote(id, late);
        vm.expectRevert(bytes("Commitment mismatch"));
        vm.prank(jury[0]);
        oracle.revealVote(id, EventOracle.Answer.No, salt(0));
        reveal(id, 0, Y);
        require(oracle.revealed(id, jury[0]), "revealed");
        vm.expectRevert(bytes("Invalid reveal"));
        vm.prank(jury[0]);
        oracle.revealVote(id, EventOracle.Answer.Yes, salt(0)); // double reveal
        vm.expectRevert(bytes("Invalid reveal"));
        vm.prank(jury[1]);
        oracle.revealVote(id, EventOracle.Answer.Yes, salt(1)); // never committed
        vm.expectRevert(bytes("Unknown panel"));
        oracle.tally(id, 3);
    }

    /// A sealed vote is bound to the case: the same voter, panel, answer and salt give a different
    /// hash on another case, so a vote cannot be copied from one case to another.
    function testCommitmentIncludesCaseId() public {
        uint256 id = disputedCase(EventOracle.Answer.Yes, DISPUTER);
        address voter = oracle.jurorsOf(id)[0];
        uint8 panel = oracle.panelOf(id, voter);
        bytes32 expected =
            keccak256(abi.encode(block.chainid, address(oracle), id, panel, voter, EventOracle.Answer.Yes, salt(0)));
        require(oracle.computeCommitment(id, voter, EventOracle.Answer.Yes, salt(0)) == expected, "formula");
        bytes32 otherCase =
            keccak256(abi.encode(block.chainid, address(oracle), id + 1, panel, voter, EventOracle.Answer.Yes, salt(0)));
        require(expected != otherCase, "case id not included");
    }

    /// The jury is drawn only from jurors registered before the dispute. Registering the disputer
    /// (or anyone else) after the dispute cannot put them on this jury.
    function testJuryPoolIsFixedAtDispute() public {
        uint256 id = createCase();
        toCutoff(id);
        propose(id, EventOracle.Answer.Yes, 90);
        openDispute(id, DISPUTER);
        uint256 poolSize = registry.jurorCount();
        require(oracle.juryPoolSize(id) == poolSize, "pool size");
        vm.prank(REGISTRAR);
        registry.register(DISPUTER, identity(500));
        for (uint256 i = 100; i < 130; ++i) {
            vm.prank(REGISTRAR);
            registry.register(jurorWallet(i), identity(i));
        }
        drawJury(id);
        address[10] memory jury = oracle.jurorsOf(id);
        for (uint256 k; k < 10; ++k) {
            require(jury[k] != DISPUTER, "disputer drawn");
            bool early;
            for (uint256 j; j < poolSize; ++j) {
                if (registry.jurorAt(j) == jury[k]) early = true;
            }
            require(early, "late juror drawn");
        }
    }

    /// Markets read only the outcome, so claims do not depend on the length of the case text.
    function testOutcomeOfMatchesCase() public {
        uint256 id = disputedCase(EventOracle.Answer.Yes, DISPUTER);
        runVotes(id, [N, N, N, N, N, N, N, N, N, N]);
        oracle.finalize(id);
        (bool finalized, EventOracle.Answer outcome) = oracle.outcomeOf(id);
        require(finalized && outcome == EventOracle.Answer.No, "outcomeOf");
    }

    function testBothPanelsCertifyYes() public {
        uint256 id = disputedCase(EventOracle.Answer.No, DISPUTER);
        runVotes(id, [Y, Y, Y, Y, Y, Y, Y, N, Y, Y]); // 5:0 / 4:1
        (uint256 y1, uint256 n1,) = oracle.tally(id, 1);
        (uint256 y2, uint256 n2,) = oracle.tally(id, 2);
        require(y1 == 5 && n1 == 0 && y2 == 4 && n2 == 1, "tally");
        oracle.finalize(id);
        assertOutcome(id, EventOracle.Answer.Yes, EventOracle.Reason.PanelAgreement);
    }

    function testBothPanelsCertifyNoWithFourVotesEach() public {
        uint256 id = disputedCase(EventOracle.Answer.Yes, DISPUTER);
        runVotes(id, [N, N, N, N, NONE, N, N, N, N, NONE]); // one silent juror per panel
        oracle.finalize(id);
        assertOutcome(id, EventOracle.Answer.No, EventOracle.Reason.PanelAgreement);
    }

    /// Both panels abstain (at least 4 Unresolved each): the case certifies Unresolved. On a
    /// disputed case that differs from the LLM answer, so the dispute wins and the bond is refunded.
    function testUnanimousUnresolvedCertifiesAndRefundsBond() public {
        uint256 id = disputedCase(EventOracle.Answer.Yes, DISPUTER);
        runVotes(id, [A, A, A, A, NONE, A, A, A, A, Y]);
        oracle.finalize(id);
        assertOutcome(id, EventOracle.Answer.Unresolved, EventOracle.Reason.PanelAgreement);
        require(oracle.getCase(id).bondStatus == EventOracle.BondStatus.Refundable, "refundable");
        uint256 before = DISPUTER.balance;
        vm.prank(DISPUTER);
        oracle.claimBond(id);
        require(DISPUTER.balance - before == BOND, "bond refunded");

        uint256 escalated = escalatedCase(50);
        runVotes(escalated, [A, A, A, A, A, A, A, A, A, A]);
        oracle.finalize(escalated);
        assertOutcome(escalated, EventOracle.Answer.Unresolved, EventOracle.Reason.PanelAgreement);
    }

    // When the panels do not certify, a disputed case keeps the LLM answer (the dispute must win
    // to change it) and an escalated case is Unresolved. The LLM below says No, so a surviving
    // No shows the fallback rather than a certified result.

    function testOnePanelCannotCertifyAlone() public {
        uint256 id = disputedCase(EventOracle.Answer.No, DISPUTER);
        runVotes(id, [Y, Y, Y, Y, N, Y, Y, N, N, N]); // 4:1 Yes / 2:3
        oracle.finalize(id);
        assertOutcome(id, EventOracle.Answer.No, EventOracle.Reason.NoPanelAgreement);
    }

    function testSecondPanelBlocksWrongFourVoteEndorsement() public {
        uint256 id = disputedCase(EventOracle.Answer.Yes, DISPUTER);
        runVotes(id, [N, N, N, N, Y, Y, Y, Y, Y, Y]); // panel 1 says No 4:1, panel 2 says Yes 5:0
        oracle.finalize(id);
        assertOutcome(id, EventOracle.Answer.Yes, EventOracle.Reason.NoPanelAgreement);
    }

    function testAbstentionsCountAsRevealsButNotVotes() public {
        uint256 id = disputedCase(EventOracle.Answer.No, DISPUTER);
        runVotes(id, [Y, Y, Y, A, A, Y, Y, Y, Y, Y]); // panel 1 has 5 reveals but only 3 Yes
        (,, uint256 abstain) = oracle.tally(id, 1);
        require(abstain == 2, "abstain");
        oracle.finalize(id);
        assertOutcome(id, EventOracle.Answer.No, EventOracle.Reason.NoPanelAgreement);
    }

    function testInsufficientReveals() public {
        uint256 id = disputedCase(EventOracle.Answer.No, DISPUTER);
        runVotes(id, [Y, Y, Y, Y, Y, Y, Y, Y, NONE, NONE]); // panel 2 reveals only 3
        oracle.finalize(id);
        assertOutcome(id, EventOracle.Answer.No, EventOracle.Reason.InsufficientReveals);
    }

    function testCommittedButUnrevealedVotesDoNotCount() public {
        uint256 id = disputedCase(EventOracle.Answer.No, DISPUTER);
        for (uint256 i; i < 10; ++i) commit(id, i, Y);
        vm.warp(oracle.getCase(id).commitEnd);
        for (uint256 i; i < 7; ++i) reveal(id, i, Y); // panel 2 reveals only 2
        vm.warp(oracle.getCase(id).revealEnd);
        oracle.finalize(id);
        assertOutcome(id, EventOracle.Answer.No, EventOracle.Reason.InsufficientReveals);
    }

    /// Too few reveals: the dispute fails, the LLM answer stands and the bond is lost.
    function testDisputedCaseWithInsufficientRevealsKeepsLLMAnswer() public {
        uint256 yes = disputedCase(EventOracle.Answer.Yes, DISPUTER);
        runVotes(yes, [NONE, NONE, NONE, NONE, NONE, NONE, NONE, NONE, NONE, NONE]);
        oracle.finalize(yes);
        assertOutcome(yes, EventOracle.Answer.Yes, EventOracle.Reason.InsufficientReveals);
        require(oracle.getCase(yes).bondStatus == EventOracle.BondStatus.Forfeited, "forfeited");

        uint256 no = disputedCase(EventOracle.Answer.No, DISPUTER);
        runVotes(no, [N, N, N, N, N, Y, Y, Y, NONE, NONE]); // panel 2 reveals only 3
        oracle.finalize(no);
        assertOutcome(no, EventOracle.Answer.No, EventOracle.Reason.InsufficientReveals);
        require(oracle.jurorFund() == 2 * BOND, "juror fund");
    }

    /// Full turnout but split panels: the dispute fails and the LLM answer stands.
    function testDisputedCaseWithNoPanelAgreementKeepsLLMAnswer() public {
        uint256 yes = disputedCase(EventOracle.Answer.Yes, DISPUTER);
        runVotes(yes, [N, N, N, Y, Y, N, N, Y, Y, Y]); // 2:3 / 3:2
        oracle.finalize(yes);
        assertOutcome(yes, EventOracle.Answer.Yes, EventOracle.Reason.NoPanelAgreement);

        uint256 no = disputedCase(EventOracle.Answer.No, DISPUTER);
        runVotes(no, [Y, Y, Y, Y, Y, Y, Y, Y, N, N]); // 5:0 Yes / 3:2 Yes: one vote short
        oracle.finalize(no);
        assertOutcome(no, EventOracle.Answer.No, EventOracle.Reason.NoPanelAgreement);
        require(oracle.jurorFund() == 2 * BOND, "juror fund");
    }

    /// An escalated case has no LLM answer to fall back on: without agreement it is Unresolved.
    function testEscalatedCaseWithoutAgreementIsUnresolved() public {
        uint256 split = escalatedCase(60);
        runVotes(split, [Y, Y, Y, Y, N, Y, Y, N, N, N]); // 4:1 Yes / 2:3 (demo case 5)
        oracle.finalize(split);
        assertOutcome(split, EventOracle.Answer.Unresolved, EventOracle.Reason.NoPanelAgreement);

        uint256 silent = escalatedCase(40);
        runVotes(silent, [Y, Y, Y, Y, Y, Y, Y, Y, NONE, NONE]); // panel 2 reveals only 3
        oracle.finalize(silent);
        assertOutcome(silent, EventOracle.Answer.Unresolved, EventOracle.Reason.InsufficientReveals);
    }

    function testFinalizeHappensOnce() public {
        uint256 id = disputedCase(EventOracle.Answer.Yes, DISPUTER);
        vm.expectRevert(bytes("Wrong phase"));
        oracle.finalize(id); // commit window still open
        runVotes(id, [Y, Y, Y, Y, Y, Y, Y, Y, Y, Y]);
        oracle.finalize(id);
        require(oracle.phase(id) == EventOracle.Phase.Finalized, "finalized");
        vm.expectRevert(bytes("Wrong phase"));
        oracle.finalize(id);
        address juror = oracle.jurorsOf(id)[0];
        vm.expectRevert(bytes("Wrong phase"));
        vm.prank(juror);
        oracle.revealVote(id, EventOracle.Answer.Yes, salt(0));
    }

    // ---- helpers ----

    /// Ten distinct registered jurors, five per panel, matching jurorsOf order.
    function assertValidJury(uint256 id) private view {
        address[10] memory jury = oracle.jurorsOf(id);
        uint256 panelOne;
        for (uint256 i; i < 10; ++i) {
            require(registry.isJuror(jury[i]), "unregistered juror");
            for (uint256 j; j < i; ++j) require(jury[i] != jury[j], "duplicate juror");
            uint8 panel = oracle.panelOf(id, jury[i]);
            require(panel == (i < 5 ? 1 : 2), "panel");
            if (panel == 1) ++panelOne;
        }
        require(panelOne == 5, "5 + 5");
    }
}
