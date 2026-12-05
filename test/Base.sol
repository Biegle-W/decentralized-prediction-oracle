// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {JurorRegistry} from "../src/JurorRegistry.sol";
import {EventOracle} from "../src/EventOracle.sol";
import {PredictionMarket} from "../src/PredictionMarket.sol";

/// @dev Minimal subset of Foundry cheatcodes (no forge-std).
interface Vm {
    function warp(uint256 timestamp) external;
    function prank(address sender) external;
    function expectRevert(bytes calldata reason) external;
    function deal(address account, uint256 balance) external;
    function sign(uint256 privateKey, bytes32 digest) external pure returns (uint8 v, bytes32 r, bytes32 s);
    function addr(uint256 privateKey) external pure returns (address);
    function roll(uint256 blockNumber) external;
    function setBlockhash(uint256 blockNumber, bytes32 blockHash) external;
    function expectEmit(address emitter) external;
}

/// @dev Shared deployment (registry, oracle, market) and helpers for the test suites.
abstract contract Base {
    Vm internal constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));

    address internal constant REGISTRAR = address(uint160(uint256(keccak256("registrar"))));
    /// @dev Test private key of the LLM resolver; RESOLVER is its address (set in deploy).
    uint256 internal constant RESOLVER_KEY = uint256(keccak256("llm resolver key"));
    address internal constant DISPUTER = address(uint160(uint256(keccak256("disputer"))));
    address internal constant WHALE = address(uint160(uint256(keccak256("whale"))));
    address internal constant TRADER1 = address(uint160(uint256(keccak256("trader 1"))));
    address internal constant TRADER2 = address(uint160(uint256(keccak256("trader 2"))));

    bytes32 internal constant DIGEST = keccak256("evidence bundle");
    bytes32 internal constant ATTESTATION = keccak256("attestation");
    uint32 internal constant WINDOW = 10;
    /// @dev The registrar's secret pepper: one fixed value per deployment, never per person.
    bytes32 internal constant PEPPER = keccak256("demo registrar pepper");
    string internal constant MODEL = "offline-stub-v1";
    string internal constant REPORT = "resolver/out/case-1.json";
    uint256 internal constant BOND = 0.1 ether;

    // Ballot codes for runVotes: no vote, Yes, No, or an explicit abstain (reveal Unresolved).
    uint8 internal constant NONE = 0;
    uint8 internal constant Y = 1;
    uint8 internal constant N = 2;
    uint8 internal constant A = 3;

    address internal RESOLVER;
    JurorRegistry internal registry;
    EventOracle internal oracle;
    PredictionMarket internal market;

    function deploy() internal {
        vm.warp(100);
        vm.roll(100);
        RESOLVER = vm.addr(RESOLVER_KEY);
        registry = new JurorRegistry(REGISTRAR, RESOLVER);
        oracle = new EventOracle(address(registry), RESOLVER);
        market = new PredictionMarket(address(oracle), address(registry));
        vm.prank(REGISTRAR);
        registry.setMarket(address(market));
    }

    function jurorWallet(uint256 i) internal pure returns (address) {
        return address(uint160(uint256(keccak256(abi.encode("juror", i)))));
    }

    /// @dev Identity commitment (no personal data), from a fictional ID:
    /// keccak256(abi.encode(keccak256(normalizedGovernmentId), registrarPepper)).
    function identity(uint256 i) internal pure returns (bytes32) {
        return keccak256(abi.encode(keccak256(abi.encode("fictional-gov-id", i)), PEPPER));
    }

    function registerJurors(uint256 count) internal {
        for (uint256 i; i < count; ++i) {
            vm.prank(REGISTRAR);
            registry.register(jurorWallet(i), identity(i));
        }
    }

    /// @dev Cutoff 5 s in the future so the market is open (BeforeCutoff).
    function createCase() internal returns (uint256) {
        return oracle.createCase("Did Station West record at least 25 mm?", "Use the station report", block.timestamp + 5, WINDOW);
    }

    function toCutoff(uint256 id) internal {
        vm.warp(oracle.getCase(id).cutoff);
    }

    /// @dev Signs a proposal with `key`, packed as r, s, v (65 bytes).
    function signProposal(
        uint256 key,
        uint256 id,
        EventOracle.Answer answer,
        uint8 confidence,
        bytes32 digest,
        bytes32 attestation,
        string memory modelId,
        string memory reportURI
    ) internal view returns (bytes memory) {
        (uint8 v, bytes32 r, bytes32 s) =
            vm.sign(key, oracle.proposalDigest(id, answer, confidence, digest, attestation, modelId, reportURI));
        return abi.encodePacked(r, s, v);
    }

    /// @dev Posts a proposal signed by the resolver; the test contract relays it.
    function propose(uint256 id, EventOracle.Answer answer, uint8 confidence) internal {
        bytes memory sig = signProposal(RESOLVER_KEY, id, answer, confidence, DIGEST, ATTESTATION, MODEL, REPORT);
        oracle.proposeLLM(id, answer, confidence, DIGEST, ATTESTATION, MODEL, REPORT, sig);
    }

    /// @dev Moves to the block after the scheduled draw block and draws the jury.
    function drawJury(uint256 id) internal {
        vm.roll(oracle.getCase(id).drawBlock + 1);
        oracle.drawJury(id);
    }

    /// @dev `who` disputes case `id`, paying the bond, without drawing the jury.
    function openDispute(uint256 id, address who) internal {
        vm.deal(who, who.balance + BOND);
        vm.prank(who);
        oracle.dispute{value: BOND}(id, "counter-evidence.txt", keccak256("counter"));
    }

    /// @dev Creates a case, posts an LLM answer at the cutoff, has `who` dispute it with the bond,
    /// and draws the jury in a later block.
    function disputedCase(EventOracle.Answer llmAnswer, address who) internal returns (uint256 id) {
        id = createCase();
        toCutoff(id);
        propose(id, llmAnswer, 90);
        openDispute(id, who);
        drawJury(id);
    }

    /// @dev Creates a case, has the LLM escalate it (Unresolved) and draws the jury.
    function escalatedCase(uint8 confidence) internal returns (uint256 id) {
        id = createCase();
        toCutoff(id);
        propose(id, EventOracle.Answer.Unresolved, confidence);
        drawJury(id);
    }

    function salt(uint256 i) internal pure returns (bytes32) {
        return keccak256(abi.encode("salt", i));
    }

    function ballot(uint8 code) internal pure returns (EventOracle.Answer) {
        if (code == Y) return EventOracle.Answer.Yes;
        if (code == N) return EventOracle.Answer.No;
        return EventOracle.Answer.Unresolved;
    }

    function commit(uint256 id, uint256 i, uint8 code) internal {
        address voter = oracle.jurorsOf(id)[i];
        bytes32 hash = oracle.computeCommitment(id, voter, ballot(code), salt(i));
        vm.prank(voter);
        oracle.commitVote(id, hash);
    }

    function reveal(uint256 id, uint256 i, uint8 code) internal {
        vm.prank(oracle.jurorsOf(id)[i]);
        oracle.revealVote(id, ballot(code), salt(i));
    }

    /// @dev Drawn juror i (0-4 = panel 1, 5-9 = panel 2) commits and reveals codes[i]; then the
    /// clock moves past the reveal window so the case is Ready.
    function runVotes(uint256 id, uint8[10] memory codes) internal {
        for (uint256 i; i < 10; ++i) if (codes[i] != NONE) commit(id, i, codes[i]);
        vm.warp(oracle.getCase(id).commitEnd);
        for (uint256 i; i < 10; ++i) if (codes[i] != NONE) reveal(id, i, codes[i]);
        vm.warp(oracle.getCase(id).revealEnd);
    }

    function buy(address trader, uint256 id, EventOracle.Answer side, uint256 amount) internal {
        vm.deal(trader, trader.balance + amount);
        vm.prank(trader);
        market.buy{value: amount}(id, side);
    }

    function claim(address trader, uint256 id) internal returns (uint256 paid) {
        uint256 before = trader.balance;
        vm.prank(trader);
        market.claim(id);
        paid = trader.balance - before;
    }
}
