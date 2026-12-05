// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {EventOracle} from "./EventOracle.sol";
import {JurorRegistry} from "./JurorRegistry.sol";

/// @title PredictionMarket
/// @notice Minimal Yes/No market settled by the EventOracle.
/// Winners split the whole pool in proportion to what each paid on the winning side. An
/// Unresolved outcome refunds both sides. Registered jurors, the LLM resolver wallet and the
/// identity verifier can never trade from those wallets. The check is by wallet only, so it cannot
/// see bets the same person places from another wallet.
contract PredictionMarket {
    EventOracle public immutable oracle;
    JurorRegistry public immutable registry;

    /// @notice caseId => side => trader => wei staked.
    mapping(uint256 => mapping(EventOracle.Answer => mapping(address => uint256))) public stakeOf;
    /// @notice caseId => side => total wei staked on that side.
    mapping(uint256 => mapping(EventOracle.Answer => uint256)) public pool;
    /// @notice True once a wallet has bought on any case; such a wallet can never become a juror.
    mapping(address => bool) public hasTraded;

    event Bought(uint256 indexed caseId, address indexed trader, EventOracle.Answer side, uint256 amount);
    event Claimed(uint256 indexed caseId, address indexed trader, uint256 amount);

    constructor(address oracle_, address registry_) {
        require(oracle_ != address(0) && registry_ != address(0), "Invalid setup");
        oracle = EventOracle(oracle_);
        registry = JurorRegistry(registry_);
    }

    /// @notice Stakes msg.value on `side`. Trading closes at the cutoff, so nobody can trade once
    /// the outcome can be observed or while the LLM proposal is being prepared.
    function buy(uint256 caseId, EventOracle.Answer side) external payable {
        require(side != EventOracle.Answer.Unresolved && msg.value > 0, "Invalid order");
        require(!registry.isJuror(msg.sender), "Jurors cannot trade");
        // The resolver signs the LLM answer, so it must never hold a position it could favor.
        require(msg.sender != oracle.resolver(), "Resolver cannot trade");
        // The identity verifier decides who may be a juror, so it must not bet either.
        require(msg.sender != registry.registrar(), "Verifier cannot trade");
        // phase() reverts "Unknown case" for a missing case.
        require(oracle.phase(caseId) == EventOracle.Phase.BeforeCutoff, "Market closed");
        stakeOf[caseId][side][msg.sender] += msg.value;
        pool[caseId][side] += msg.value;
        hasTraded[msg.sender] = true;
        emit Bought(caseId, msg.sender, side, msg.value);
    }

    /// @notice Pays out the caller's winnings (or refund) once the oracle case is finalized.
    function claim(uint256 caseId) external {
        (bool finalized, EventOracle.Answer outcome) = oracle.outcomeOf(caseId);
        require(finalized, "Not finalized");
        uint256 yes = stakeOf[caseId][EventOracle.Answer.Yes][msg.sender];
        uint256 no = stakeOf[caseId][EventOracle.Answer.No][msg.sender];
        uint256 amount;
        if (outcome == EventOracle.Answer.Unresolved) {
            amount = yes + no;
        } else {
            uint256 winningPool = pool[caseId][outcome];
            if (winningPool == 0) {
                amount = yes + no; // nobody backed the outcome: refund everyone
            } else {
                uint256 total = pool[caseId][EventOracle.Answer.Yes] + pool[caseId][EventOracle.Answer.No];
                uint256 stake = outcome == EventOracle.Answer.Yes ? yes : no;
                amount = stake * total / winningPool; // rounds down; dust stays in the contract
            }
        }
        require(amount > 0, "Nothing to claim");
        // Update the state before sending money, so a second call made during the transfer finds zero stakes.
        stakeOf[caseId][EventOracle.Answer.Yes][msg.sender] = 0;
        stakeOf[caseId][EventOracle.Answer.No][msg.sender] = 0;
        emit Claimed(caseId, msg.sender, amount);
        (bool ok,) = payable(msg.sender).call{value: amount}("");
        require(ok, "Transfer failed");
    }

    function positionOf(uint256 caseId, address trader) external view returns (uint256 yes, uint256 no) {
        return (stakeOf[caseId][EventOracle.Answer.Yes][trader], stakeOf[caseId][EventOracle.Answer.No][trader]);
    }
}
