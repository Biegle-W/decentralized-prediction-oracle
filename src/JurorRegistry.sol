// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/// @dev The only market call the registry needs: whether a wallet has ever traded.
interface IMarket {
    function hasTraded(address trader) external view returns (bool);
}

/// @title JurorRegistry
/// @notice The list of verified jurors for Layer 2 dispute panels.
/// The registrar (an identity verifier) checks a real person off-chain and stores only
/// `identityCommitment = keccak256(abi.encode(keccak256(normalizedGovernmentId), registrarPepper))`.
/// `registrarPepper` is the verifier's secret, the same for every person and never put on-chain.
/// Because it is fixed, the same person always gives the same commitment, so a second
/// registration is caught. Because it is secret, outsiders cannot guess IDs from a commitment.
/// No personal data reaches the chain. One commitment maps to one wallet, so each person gets
/// exactly one vote: votes are not weighted by tokens, so a whale gains nothing.
contract JurorRegistry {
    address public immutable registrar;
    /// @notice The LLM resolver wallet. Like the registrar, it has a role in resolution, so it can never be a juror.
    address public immutable resolver;
    /// @notice The prediction market whose traders are barred from jury duty (set once).
    address public market;

    mapping(bytes32 => bool) public identityUsed;
    mapping(address => bytes32) public identityOf;
    address[] private jurorList;

    event JurorRegistered(address indexed wallet, bytes32 indexed identityCommitment);

    modifier onlyRegistrar() {
        require(msg.sender == registrar, "Only registrar");
        _;
    }

    constructor(address registrar_, address resolver_) {
        require(registrar_ != address(0), "Invalid registrar");
        require(resolver_ != address(0), "Invalid resolver");
        registrar = registrar_;
        resolver = resolver_;
    }

    /// @notice Links the market so registration can reject wallets that have traded.
    function setMarket(address market_) external onlyRegistrar {
        require(market == address(0), "Market set");
        require(market_ != address(0), "Invalid market");
        market = market_;
    }

    /// @notice Registers one verified person as a juror wallet.
    /// @dev The market must be linked first, so the trader check applies from the very first
    /// registration. A wallet that has ever traded has a bet on some outcome and cannot become a
    /// juror; the market enforces the reverse (a juror can never trade). The registrar and the LLM
    /// resolver wallets are also excluded, so nobody with a role in resolution sits on a jury.
    function register(address wallet, bytes32 identityCommitment) external onlyRegistrar {
        require(market != address(0), "Market not set");
        require(wallet != address(0) && identityCommitment != 0, "Invalid juror");
        require(wallet != registrar && wallet != resolver, "Role cannot be juror");
        require(!identityUsed[identityCommitment], "Identity already registered");
        require(identityOf[wallet] == 0, "Already juror");
        require(!IMarket(market).hasTraded(wallet), "Trader cannot be juror");
        identityUsed[identityCommitment] = true;
        identityOf[wallet] = identityCommitment;
        jurorList.push(wallet);
        emit JurorRegistered(wallet, identityCommitment);
    }

    function isJuror(address wallet) external view returns (bool) {
        return identityOf[wallet] != 0;
    }

    function jurorCount() external view returns (uint256) {
        return jurorList.length;
    }

    function jurorAt(uint256 index) external view returns (address) {
        return jurorList[index];
    }
}
